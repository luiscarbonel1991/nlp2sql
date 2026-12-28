"""Reading the schema while another session locks one of its tables, against the docker PostgreSQL (#164).

Measured on 0.2.5: while another session held ACCESS EXCLUSIVE on a table of the schema
(ALTER TABLE, VACUUM FULL, LOCK TABLE in an open transaction), or waited for it behind a
reader, get_tables() and connect() waited until the lock was released, without limit:
pg_total_relation_size() and pg_get_expr(adbin, adrelid) open the table, on every
PostgreSQL version, here 16. The schema reads now take no lock and run under
NLP2SQL_SCHEMA_TIMEOUT.

Every schema, table and lock here is this file's own (it164_*), each lock is held for a
moment, and every wait is bounded by asyncio.wait_for, so that a regression fails here
instead of hanging.
"""

import asyncio
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import psycopg2
import pytest
from fakes.fake_openai import FakeOpenAI
from psycopg2 import sql

import nlp2sql
from nlp2sql import ProviderConfig
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.config.settings import settings
from nlp2sql.exceptions import QueryGenerationException, SchemaException
from nlp2sql.ports.schema_repository import TableInfo

pytestmark = pytest.mark.integration

# Seconds: asyncio.wait_for's bound on a read under a lock, and what a read that takes no
# lock stays under
BOUND = 20
PROMPT = 5
ADVICE = (
    "Another session may hold a lock on a table of the schema (such as a migration or an open transaction), "
    "or the catalog is slow to read: set NLP2SQL_SCHEMA_TIMEOUT to more seconds, or to 0 for no limit."
)
STOPPED = (
    "reading the schema stopped after 1 s (NLP2SQL_SCHEMA_TIMEOUT): canceling statement due to statement timeout. "
    f"{ADVICE}"
)


def _run(url: str, statement: sql.Composable | str, params: tuple = ()) -> list[tuple]:
    conn = psycopg2.connect(url)
    conn.autocommit = True
    try:
        with conn.cursor() as cursor:
            cursor.execute(statement, params)
            return cursor.fetchall() if cursor.description else []
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def default_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "schema_timeout", 60)
    monkeypatch.setattr(settings, "connect_timeout", 10)


@pytest.fixture
def shop(postgres_available: str) -> Iterator[tuple[str, str]]:
    """The URL, and schema it164_<hex>: customers, orders with column defaults, invoices with a generated column."""
    name = f"it164_{uuid.uuid4().hex[:8]}"
    schema = sql.Identifier(name)
    _run(postgres_available, sql.SQL("CREATE SCHEMA {}").format(schema))
    try:
        for statement in (
            "CREATE TABLE {s}.customers (id serial PRIMARY KEY, name text NOT NULL)",
            "CREATE TABLE {s}.orders (id serial PRIMARY KEY, customer_id integer REFERENCES {s}.customers (id), "
            "total numeric(10, 2) DEFAULT 0, status text DEFAULT 'new', created_at timestamptz DEFAULT now())",
            "CREATE INDEX ON {s}.orders (customer_id)",
            "CREATE TABLE {s}.invoices (id serial PRIMARY KEY, amount numeric(10, 2) NOT NULL, "
            "with_tax numeric(10, 2) GENERATED ALWAYS AS (amount * 1.21) STORED)",
            "INSERT INTO {s}.customers (name) SELECT 'customer ' || n FROM generate_series(1, 3) n",
            "INSERT INTO {s}.orders (customer_id, total) SELECT 1 + mod(n, 3), n FROM generate_series(1, 500) n",
            "INSERT INTO {s}.invoices (amount) SELECT n FROM generate_series(1, 10) n",
            "ANALYZE {s}.customers, {s}.orders, {s}.invoices",
        ):
            _run(postgres_available, sql.SQL(statement).format(s=schema))
        yield postgres_available, name
    finally:
        _run(postgres_available, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


def _lock_statement(schema: str, table: str) -> sql.Composed:
    return sql.SQL("LOCK TABLE {}.{} IN ACCESS EXCLUSIVE MODE").format(sql.Identifier(schema), sql.Identifier(table))


@contextmanager
def _locked(url: str, schema: str, table: str = "orders") -> Iterator[Callable[[], bool]]:
    """Another session holds ACCESS EXCLUSIVE on the table, as ALTER TABLE does, until the block ends.

    It yields whether the session still holds the lock.
    """
    conn = psycopg2.connect(url)
    holder = conn.get_backend_pid()
    held = "SELECT 1 FROM pg_locks WHERE pid = %s AND mode = 'AccessExclusiveLock' AND granted"
    try:
        with conn.cursor() as cursor:
            cursor.execute(_lock_statement(schema, table))
        yield lambda: bool(_run(url, held, (holder,)))
    finally:
        conn.rollback()
        conn.close()


@contextmanager
def _lock_queued(url: str, schema: str, table: str = "orders") -> Iterator[Callable[[], bool]]:
    """A session waits for ACCESS EXCLUSIVE behind an open transaction that read the table.

    What a migration does on a busy database: every session that opens the table after it
    waits too, until the reader ends. It yields whether the session still waits.
    """
    reader, migration = psycopg2.connect(url), psycopg2.connect(url)
    waiting = migration.get_backend_pid()

    def migrate() -> None:
        with migration.cursor() as cursor:
            cursor.execute("SET lock_timeout = '30s'")
            try:
                cursor.execute(_lock_statement(schema, table))
            except psycopg2.Error:
                migration.rollback()

    thread = threading.Thread(target=migrate, daemon=True)
    try:
        with reader.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT count(*) FROM {}.{}").format(sql.Identifier(schema), sql.Identifier(table)))
        thread.start()
        deadline = time.monotonic() + 10
        queued = "SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted"
        while not _run(url, queued, (waiting,)):
            assert time.monotonic() < deadline, "the migration's lock never queued"
            time.sleep(0.05)
        yield lambda: bool(_run(url, queued, (waiting,)))
    finally:
        reader.rollback()
        reader.close()
        thread.join(timeout=30)
        migration.rollback()
        migration.close()


def _shape(table: TableInfo) -> tuple:
    """What a schema read tells of a table, without when it was read."""
    return (
        table.name,
        table.schema,
        table.columns,
        table.primary_keys,
        table.foreign_keys,
        table.indexes,
        table.row_count,
        table.size_bytes,
    )


async def _bounded(read: Any) -> tuple[Any, float]:  # noqa: ANN401 - an awaitable and its result
    started = time.monotonic()
    result = await asyncio.wait_for(read, timeout=BOUND)
    return result, time.monotonic() - started


@pytest.mark.asyncio
@pytest.mark.parametrize("lock", [_locked, _lock_queued], ids=["lock-held", "lock-queued"])
async def test_get_tables_does_not_wait_for_a_lock_on_a_table(shop: tuple[str, str], lock: Any) -> None:  # noqa: ANN401
    url, schema = shop
    repository = PostgreSQLRepository(url, schema_name=schema)
    unlocked = {table.name: _shape(table) for table in await repository.get_tables(force_refresh=True)}

    with lock(url, schema) as locking:
        tables, elapsed = await _bounded(repository.get_tables(force_refresh=True))
        # The read did not wait for the lock to go
        assert locking()

    assert elapsed < PROMPT
    # Sizes and defaults as without the lock
    assert {table.name: _shape(table) for table in tables} == unlocked
    orders = next(table for table in tables if table.name == "orders")
    defaults = {column["name"]: column["default"] for column in orders.columns}
    assert defaults == {
        "id": f"nextval('{schema}.orders_id_seq'::regclass)",
        "customer_id": None,
        "total": "0",
        "status": "'new'::text",
        "created_at": "now()",
    }
    # Pages of the table and of its two indexes, 8 kB each, after ANALYZE
    assert orders.size_bytes > 0
    assert orders.size_bytes % 8192 == 0
    assert orders.row_count == 500  # noqa: PLR2004


@pytest.mark.asyncio
async def test_the_other_schema_reads_do_not_wait_for_a_lock(shop: tuple[str, str]) -> None:
    url, schema = shop
    repository = PostgreSQLRepository(url, schema_name=schema)
    tables = {table.name: _shape(table) for table in await repository.get_tables(force_refresh=True)}
    unlocked_info = _shape(await repository.get_table_info("orders"))
    unlocked_metadata = await repository.get_schema_metadata()

    with _locked(url, schema) as locking:
        info, info_elapsed = await _bounded(repository.get_table_info("orders"))
        found, search_elapsed = await _bounded(repository.search_tables("ord"))
        related, related_elapsed = await _bounded(repository.get_related_tables("customers"))
        metadata, metadata_elapsed = await _bounded(repository.get_schema_metadata())
        assert locking()

    assert max(info_elapsed, search_elapsed, related_elapsed, metadata_elapsed) < PROMPT
    assert _shape(info) == unlocked_info
    assert [_shape(table) for table in found] == [unlocked_info]
    assert [_shape(table) for table in related] == [unlocked_info]
    # get_tables() and get_table_info() read the same columns, rows and size (the bulk
    # query of get_tables() reads no indexes)
    assert (info.columns, info.row_count, info.size_bytes) == tuple(tables["orders"][i] for i in (2, 6, 7))
    assert (metadata.total_tables, metadata.total_size_bytes) == (3, unlocked_metadata.total_size_bytes)
    assert metadata.total_size_bytes == sum(shape[-1] for shape in tables.values())


@pytest.mark.asyncio
async def test_connect_does_not_wait_for_a_lock_on_a_table(shop: tuple[str, str], fake_openai: FakeOpenAI) -> None:
    url, schema = shop

    with _locked(url, schema) as locking:
        nlp, elapsed = await _bounded(
            nlp2sql.connect(url, provider=ProviderConfig(provider="openai", api_key="sk-test"), schema=schema)
        )
        assert locking()

    assert elapsed < PROMPT
    assert nlp is not None


@pytest.mark.asyncio
async def test_a_read_that_must_wait_stops_at_the_schema_timeout(
    shop: tuple[str, str], monkeypatch: pytest.MonkeyPatch, fake_openai: FakeOpenAI
) -> None:
    # The expression of a generated column can only be read from its table: that read waits
    # for the lock, up to NLP2SQL_SCHEMA_TIMEOUT
    url, schema = shop
    monkeypatch.setattr(settings, "schema_timeout", 1)

    with _locked(url, schema, "invoices"):
        started = time.monotonic()
        with pytest.raises(SchemaException) as raised:
            await asyncio.wait_for(PostgreSQLRepository(url, schema_name=schema).get_tables(), timeout=BOUND)
        elapsed = time.monotonic() - started
        with pytest.raises(QueryGenerationException) as connecting:
            await asyncio.wait_for(
                nlp2sql.connect(url, provider=ProviderConfig(provider="openai", api_key="sk-test"), schema=schema),
                timeout=BOUND,
            )

    assert str(raised.value) == f"Failed to get tables: {STOPPED}"
    assert 1 <= elapsed < PROMPT
    assert (
        str(connecting.value)
        == f"Service initialization failed: Schema initialization failed: Failed to get tables: {STOPPED}"
    )
    assert fake_openai.requests == []
    # Without the lock, the expression is read
    invoices = await PostgreSQLRepository(url, schema_name=schema).get_table_info("invoices")
    assert {column["name"]: column["default"] for column in invoices.columns}["with_tax"] == "(amount * 1.21)"


class _OneConnection:
    """The one connection of a "pool": close() gives it back and ends its transaction, as a pool does.

    ``ending`` is how: "commit" or "rollback". A plain SET outlives a commit.
    """

    def __init__(self, conn: Any, ending: str) -> None:  # noqa: ANN401 - psycopg2's connection
        self.conn = conn
        self.ending = ending

    def cursor(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - psycopg2's cursor
        return self.conn.cursor(*args, **kwargs)

    def fileno(self) -> int:
        return self.conn.fileno()

    def close(self) -> None:
        getattr(self.conn, self.ending)()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["commit", "rollback"])
async def test_the_schema_timeout_lasts_for_the_read_only(shop: tuple[str, str], ending: str) -> None:
    url, schema = shop
    conn = psycopg2.connect(url)
    try:
        conn.set_session(readonly=True)
        repository = PostgreSQLRepository(url, schema_name=schema)
        repository._get_connection = lambda: _OneConnection(conn, ending)

        read = await asyncio.to_thread(repository._execute_query, "SHOW statement_timeout")
        after = await asyncio.to_thread(repository._execute_query, "SHOW statement_timeout", schema_read=False)
    finally:
        conn.close()

    assert read == [{"statement_timeout": "1min"}]
    # SET LOCAL: the connection goes back to the next user with its own limit
    assert after == [{"statement_timeout": _run(url, "SHOW statement_timeout")[0][0]}]


@pytest.mark.asyncio
async def test_a_statement_timeout_in_the_url_is_kept(shop: tuple[str, str]) -> None:
    url, schema = shop
    repository = PostgreSQLRepository(f"{url}?options=-c%20statement_timeout%3D5s", schema_name=schema)

    read = await asyncio.to_thread(repository._execute_query, "SHOW statement_timeout")

    # The user's own limit: nlp2sql sets none
    assert read == [{"statement_timeout": "5s"}]


@pytest.mark.asyncio
async def test_a_table_never_vacuumed_nor_analyzed_has_no_size(shop: tuple[str, str]) -> None:
    # Its pages are not counted until VACUUM or ANALYZE (reltuples is -1 from PostgreSQL 14):
    # no size, rather than a size of 0. Autovacuum is off on it, so that it stays so
    url, schema = shop
    drafts = sql.Identifier(schema, "it164_drafts")
    _run(url, sql.SQL("CREATE TABLE {} (id integer, note text) WITH (autovacuum_enabled = off)").format(drafts))
    _run(url, sql.SQL("INSERT INTO {} SELECT n, repeat('x', 200) FROM generate_series(1, 2000) n").format(drafts))
    repository = PostgreSQLRepository(url, schema_name=schema)

    tables = {table.name: table for table in await repository.get_tables(force_refresh=True)}
    info = await repository.get_table_info("it164_drafts")
    metadata = await repository.get_schema_metadata()

    assert (tables["it164_drafts"].size_bytes, info.size_bytes) == (None, None)
    sized = [table.size_bytes for name, table in tables.items() if name != "it164_drafts"]
    assert all(size > 0 for size in sized)
    # The total leaves it out
    assert (metadata.total_tables, metadata.total_size_bytes) == (4, sum(sized))
