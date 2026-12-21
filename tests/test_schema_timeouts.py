"""The time limits of connecting and of reading the schema, without a server (#164).

Measured on 0.2.5: connect() waited as long as another session held an ACCESS EXCLUSIVE lock
on a table of the schema with a column default, because pg_total_relation_size() and
pg_get_expr(adbin, adrelid) open the table; nothing bounded a schema read; and a PostgreSQL
connection to a host that did not answer waited for the operating system, 75 s on macOS.
The database here is tests/fakes/fake_postgres.py.
tests/test_schema_timeout_against_postgres.py and tests/test_schema_timeout_against_mysql.py
run the same rules against the servers; tests/test_mysql_repository.py has MySQL's.
"""

import asyncio
import itertools
import pickle
import re
import socket
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg2
import pytest
from conftest import MockAIProvider, MockEmbeddingProvider
from fakes.fake_postgres import FakePostgres
from pydantic import ValidationError

from nlp2sql import create_and_initialize_service
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.adapters.redshift_adapter import RedshiftRepository
from nlp2sql.config.settings import Settings, settings
from nlp2sql.core.statement_timeout import names_the_limit
from nlp2sql.exceptions import QueryGenerationException, SchemaException, SchemaNotFoundException
from nlp2sql.ports.schema_repository import TableInfo

POSTGRES_URL = "postgresql://reader:s3cret@db.example.com:5432/shop"
REDSHIFT_URL = "redshift://reader:s3cret@cluster.example.com:5439/dev"
SET_TIMEOUT = "SET LOCAL statement_timeout = 60000"
ADVICE = (
    "Another session may hold a lock on a table of the schema (such as a migration or an open transaction), "
    "or the catalog is slow to read: set NLP2SQL_SCHEMA_TIMEOUT to more seconds, or to 0 for no limit."
)

# Every column the catalog paths read, whichever query asked
CATALOG_ROW = {
    "table_name": "orders",
    "table_schema": "sales",
    "table_comment": None,
    "size_bytes": 8192,
    "row_count": 2,
    "column_name": "id",
    "data_type": "integer",
    "is_nullable": "NO",
    "column_default": None,
    "character_maximum_length": None,
    "numeric_precision": 32,
    "numeric_scale": None,
    "column_comment": None,
    "referenced_table": "users",
    "referenced_column": "id",
    "referenced_schema": "sales",
    "constraint_name": "orders_user_fk",
    "index_name": "orders_pkey",
    "columns": ["id"],
    "is_unique": True,
    "is_primary": True,
    "database_name": "shop",
    "database_version": "PostgreSQL 16",
    "total_tables": 1,
    "total_size": 8192,
    "cnt": 1,
}


class FakeServerError(Exception):
    """A psycopg2 error: its SQLSTATE and primary message, as psycopg2 fills them."""

    def __init__(self, pgcode: str, message: str) -> None:
        super().__init__(f"{message}\n")
        self.pgcode = pgcode
        self.diag = SimpleNamespace(message_primary=message)


STATEMENT_TIMEOUT = "canceling statement due to statement timeout"
LOCK_TIMEOUT = "canceling statement due to lock timeout"
# What Redshift says when its statement_timeout stops a query, and when another user cancels it
CANCELED = "Query (150) canceled on user's request"


def _clock(seconds_per_call: float) -> SimpleNamespace:
    """A time module whose monotonic() moves ``seconds_per_call`` at each call: each read takes that long."""
    ticks = itertools.count(step=seconds_per_call)
    return SimpleNamespace(monotonic=lambda: next(ticks), time=time.time)


@pytest.fixture(autouse=True)
def default_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """The defaults, whatever the environment of the test run sets."""
    monkeypatch.setattr(settings, "connect_timeout", 10)
    monkeypatch.setattr(settings, "schema_timeout", 60)
    for variable in ("PGCONNECT_TIMEOUT", "PGSERVICE", "PGOPTIONS"):
        monkeypatch.delenv(variable, raising=False)


@pytest.fixture
def caches(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("NLP2SQL_EMBEDDINGS_DIR", str(tmp_path / "embeddings"))
    monkeypatch.setenv("NLP2SQL_EXAMPLES_DIR", str(tmp_path / "examples"))
    return tmp_path


@pytest.fixture
def shop(monkeypatch: pytest.MonkeyPatch, caches: Path) -> FakePostgres:
    """Database 'shop' whose schema sales has the table orders."""
    fake = FakePostgres(tables={"sales": ["orders"]}, rows=[CATALOG_ROW])
    monkeypatch.setattr(psycopg2, "connect", fake.connect)
    return fake


async def _missing_schema(repository: Any) -> None:  # noqa: ANN401 - a repository
    with pytest.raises(SchemaNotFoundException):
        await repository.get_tables("nope", force_refresh=True)


# Each schema read of PostgreSQLRepository, and the prefix of its error
READS: dict[str, tuple[Callable[[Any], Awaitable[Any]], str]] = {
    "get_tables": (lambda repository: repository.get_tables(force_refresh=True), "Failed to get tables: "),
    "get_table_info": (lambda repository: repository.get_table_info("orders"), "Failed to get table info: "),
    "search_tables": (lambda repository: repository.search_tables("ord"), "Failed to search tables: "),
    "get_related_tables": (
        lambda repository: repository.get_related_tables("orders"),
        "Failed to get related tables: ",
    ),
    "get_schema_metadata": (lambda repository: repository.get_schema_metadata(), "Failed to get schema metadata: "),
    "schema_lookup": (_missing_schema, "Failed to check that schema 'nope' exists: "),
}


async def _initialized(shop: FakePostgres, url: str = POSTGRES_URL) -> PostgreSQLRepository:
    """A repository past initialize(), whose connection test is left out of what the fake saw."""
    repository = PostgreSQLRepository(url, schema_name="sales")
    await repository.initialize()
    shop.statements.clear()
    shop.parameters.clear()
    return repository


# ── Settings ───────────────────────────────────────────────────────────

VARIABLES = {"NLP2SQL_CONNECT_TIMEOUT": ("connect_timeout", 10), "NLP2SQL_SCHEMA_TIMEOUT": ("schema_timeout", 60)}


def _settings(monkeypatch: pytest.MonkeyPatch, variable: str, value: str | None) -> Settings:
    if value is None:
        monkeypatch.delenv(variable, raising=False)
    else:
        monkeypatch.setenv(variable, value)
    return Settings(_env_file=None)


@pytest.mark.parametrize("variable", VARIABLES)
@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), ("", None), ("  ", None), ("0", 0), ("45", 45), (" 7 ", 7), ("31536000", 31536000)],
    ids=["unset", "empty", "spaces", "zero", "number", "padded", "a-year"],
)
def test_the_timeouts_take_whole_seconds(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str | None, expected: int | None
) -> None:
    field, default = VARIABLES[variable]

    assert getattr(_settings(monkeypatch, variable, value), field) == (default if expected is None else expected)


@pytest.mark.parametrize("variable", VARIABLES)
@pytest.mark.parametrize("value", ["-1", "1.5", "abc", "10s", "1e3", "+5", "31536001"])
def test_another_value_is_an_error_that_names_the_variable(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    with pytest.raises(ValidationError, match=variable):
        _settings(monkeypatch, variable, value)


@pytest.mark.parametrize("variable", VARIABLES)
def test_a_value_in_code_goes_by_the_variable_name_and_is_checked(variable: str) -> None:
    field, _ = VARIABLES[variable]

    assert getattr(Settings(_env_file=None, **{variable: 5}), field) == 5  # noqa: PLR2004
    for value in (True, 1.5, -1):
        with pytest.raises(ValidationError, match=variable):
            Settings(_env_file=None, **{variable: value})


@pytest.mark.parametrize(
    ("repository_class", "url"), [(PostgreSQLRepository, POSTGRES_URL), (RedshiftRepository, REDSHIFT_URL)]
)
@pytest.mark.parametrize("field", ["connect_timeout", "schema_timeout"])
def test_a_repository_checks_a_value_assigned_in_code(
    monkeypatch: pytest.MonkeyPatch, repository_class: type, url: str, field: str
) -> None:
    # Settings does not validate an assignment: "5" would reach the SQL as "5" * 1000
    monkeypatch.setattr(settings, field, "5")

    with pytest.raises(TypeError, match=f"NLP2SQL_{field.upper()} must be a whole number"):
        repository_class(url)


# ── Connecting ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("repository_class", "url"), [(PostgreSQLRepository, POSTGRES_URL), (RedshiftRepository, REDSHIFT_URL)]
)
def test_connect_timeout_is_given_unless_something_else_sets_one(
    monkeypatch: pytest.MonkeyPatch, repository_class: type, url: str
) -> None:
    def connect_timeout(url: str) -> str | None:
        return repository_class(url)._connection_params.get("connect_timeout")

    assert connect_timeout(url) == "10"
    # The URL's own, and a libpq service whose file may set one
    assert connect_timeout(f"{url}?connect_timeout=3") == "3"
    assert connect_timeout(f"{url}?service=warehouse") is None
    with monkeypatch.context() as patched:
        patched.setenv("PGSERVICE", "warehouse")
        assert connect_timeout(url) is None
    with monkeypatch.context() as patched:
        patched.setenv("PGCONNECT_TIMEOUT", "4")
        assert connect_timeout(url) is None
    # 0: none at all
    monkeypatch.setattr(settings, "connect_timeout", 0)
    assert connect_timeout(url) is None


@pytest.mark.asyncio
async def test_every_postgres_connection_gets_the_connect_timeout(shop: FakePostgres) -> None:
    repository = PostgreSQLRepository(POSTGRES_URL, schema_name="sales")

    await repository.get_tables(force_refresh=True)
    await repository.execute_query("SELECT 1 AS n")
    await repository.get_table_sample_data("orders")

    assert len(shop.connect_kwargs) == 4  # noqa: PLR2004 - initialize, the tables, the query, the sample
    assert {kwargs["connect_timeout"] for kwargs in shop.connect_kwargs} == {"10"}


@pytest.mark.asyncio
async def test_a_server_that_never_answers_fails_at_the_connect_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    # A local listener that never accepts: the kernel completes the TCP handshake, and the
    # server's answer never comes. 0.2.5 waited for it without limit
    monkeypatch.setattr(settings, "connect_timeout", 2)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    repository = PostgreSQLRepository(f"postgresql://reader:s3cret@127.0.0.1:{listener.getsockname()[1]}/shop")

    started = time.monotonic()
    try:
        with pytest.raises(SchemaException, match=r"^Database initialization failed: .*timeout expired"):
            # Bounded, so that a connection without a limit fails here instead of hanging
            await asyncio.wait_for(repository.initialize(), timeout=15)
    finally:
        # Resets a connection still waiting in the queue
        listener.close()

    assert time.monotonic() - started < 5  # noqa: PLR2004 - libpq stops at 2.0 s


# ── PostgreSQL: the schema reads ───────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("read", READS)
async def test_every_schema_read_runs_under_the_schema_timeout(shop: FakePostgres, read: str) -> None:
    repository = await _initialized(shop)

    await READS[read][0](repository)

    assert shop.statements
    for statement in shop.statements:
        # In the same execute as the query: no extra round trip, and it ends with the transaction
        assert statement.startswith(f"{SET_TIMEOUT}; "), statement


@pytest.mark.asyncio
async def test_queries_and_sample_rows_keep_their_own_limits(shop: FakePostgres) -> None:
    repository = await _initialized(shop)

    await repository.get_tables(force_refresh=True)
    await repository.get_table_sample_data("orders")
    await repository.execute_query("SELECT 1 AS n", timeout_seconds=30)

    assert shop.statements[0].startswith(f"{SET_TIMEOUT}; ")
    assert "WITH table_info AS" in shop.statements[0]
    # The sample rows are not a schema read, and execute_query() has timeout_seconds; nlp2sql
    # sets no lock_timeout anywhere
    assert shop.statements[1:] == [
        "SELECT * FROM sales.orders LIMIT %s",
        "SET search_path",
        "SET statement_timeout TO 30000",
        "SET default_transaction_read_only = on",
        "SELECT 1 AS n LIMIT 1001",
    ]
    assert not [statement for statement in shop.statements if "lock_timeout" in statement]


# A function that opens the table, and so waits for a lock on it: the size functions, and
# pg_get_expr() given the table's oid
OPENS_THE_TABLE = re.compile(r"\bpg_(?:total_relation|relation|table|indexes)_size\s*\(|\bpg_size_pretty\s*\(", re.I)
DEPARSE = re.compile(r"\bpg_get_expr\s*\(", re.I)
GUARDED = re.compile(
    r"\s*d\.adbin\s*,\s*CASE\s+WHEN\s+strpos\s*\(\s*d\.adbin::text\s*,\s*'\{VAR '\s*\)\s*>\s*0\s+"
    r"THEN\s+d\.adrelid\s+ELSE\s+0\s+END\s*\)",
    re.I,
)


@pytest.mark.asyncio
async def test_no_schema_read_opens_a_table(shop: FakePostgres) -> None:
    repository = await _initialized(shop)

    for read, _ in READS.values():
        await read(repository)

    sql = "\n".join(shop.statements)
    assert "WITH table_info AS" in sql
    assert "pg_attrdef" in sql
    assert not OPENS_THE_TABLE.search(sql)
    deparses = [sql[match.end() :] for match in DEPARSE.finditer(sql)]
    # The bulk query of get_tables() and of the lookup of "nope", and the columns of
    # get_table_info, search_tables and get_related_tables
    assert len(deparses) == 5  # noqa: PLR2004
    for rest in deparses:
        # The table's oid only for an expression that reads a column of the table
        assert GUARDED.match(rest), rest[:200]

    # psycopg2 reads every % of a query sent with parameters: a literal one must be %%.
    # The fake does not apply them, so they are applied here as psycopg2 would
    applied = 0
    for statement, parameters in zip(shop.statements, shop.parameters, strict=True):
        if parameters is not None:
            statement % (parameters if isinstance(parameters, dict) else tuple(parameters))
            applied += 1
    assert applied > len(READS)


@pytest.mark.asyncio
@pytest.mark.parametrize("read", READS)
async def test_a_read_stopped_by_the_schema_timeout_names_it(shop: FakePostgres, read: str) -> None:
    run, prefix = READS[read]
    repository = await _initialized(shop)
    shop.errors["pg_"] = FakeServerError("57014", STATEMENT_TIMEOUT)
    if read == "schema_lookup":
        # The tables of "nope" are read first, and there are none
        shop.errors = {"current_database()": FakeServerError("57014", STATEMENT_TIMEOUT)}

    with pytest.raises(SchemaException) as raised:
        await run(repository)

    message = f"reading the schema stopped after 60 s (NLP2SQL_SCHEMA_TIMEOUT): {STATEMENT_TIMEOUT}. {ADVICE}"
    assert str(raised.value) == f"{prefix}{message}"
    # Not the error of a query that timed out: a schema read is never repaired as one
    assert not names_the_limit(str(raised.value))


@pytest.mark.asyncio
async def test_redshift_words_count_as_the_schema_timeout_at_the_limit(shop: FakePostgres) -> None:
    # Redshift says "canceled on user's request" for its statement timeout: at or after the limit
    repository = await _initialized(shop)
    monkey_clock = iter([0.0, 61.0])
    repository_time = SimpleNamespace(monotonic=lambda: next(monkey_clock), time=time.time)
    shop.errors["WITH table_info AS"] = FakeServerError("57014", "Query (150) canceled on user's request")

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr("nlp2sql.adapters.postgres_repository.time", repository_time)
        with pytest.raises(SchemaException, match=r"^Failed to get tables: reading the schema stopped after 60 s"):
            await repository.get_tables(force_refresh=True)


@pytest.mark.asyncio
async def test_a_lock_timeout_is_not_called_nlp2sqls(shop: FakePostgres) -> None:
    # nlp2sql sets no lock_timeout: one comes from the server, the database, the role or PGOPTIONS
    repository = await _initialized(shop)
    shop.errors["WITH table_info AS"] = FakeServerError("55P03", LOCK_TIMEOUT)

    with pytest.raises(SchemaException) as raised:
        await repository.get_tables(force_refresh=True)

    assert str(raised.value) == (
        "Failed to get tables: reading the schema stopped at a lock_timeout of the server, the database, "
        f"the role or the connection (not set by nlp2sql): {LOCK_TIMEOUT}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "environment", "schema_timeout"),
    [
        (f"{POSTGRES_URL}?options=-c%20statement_timeout%3D5s", {}, 60),
        (POSTGRES_URL, {"PGOPTIONS": "-c statement-timeout=5s"}, 60),
        (POSTGRES_URL, {"PGOPTIONS": "--statement_timeout=5s"}, 60),
        (POSTGRES_URL, {}, 0),
    ],
    ids=["url-options", "pgoptions-dash", "pgoptions-long", "schema-timeout-0"],
)
async def test_a_statement_timeout_nlp2sql_did_not_set_is_not_called_its_own(
    shop: FakePostgres,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    environment: dict[str, str],
    schema_timeout: int,
) -> None:
    for variable, value in environment.items():
        monkeypatch.setenv(variable, value)
    monkeypatch.setattr(settings, "schema_timeout", schema_timeout)
    repository = await _initialized(shop, url)
    shop.errors["WITH table_info AS"] = FakeServerError("57014", STATEMENT_TIMEOUT)

    with pytest.raises(SchemaException) as raised:
        await repository.get_tables(force_refresh=True)

    # nlp2sql set none: the user's own limit applies, and is named as such
    assert not [statement for statement in shop.statements if "SET" in statement]
    assert str(raised.value) == (
        "Failed to get tables: reading the schema stopped at a statement_timeout of the server, the database, "
        f"the role or the connection (not set by nlp2sql): {STATEMENT_TIMEOUT}"
    )


@pytest.mark.asyncio
async def test_a_schema_timeout_above_postgres_limit_is_its_largest(
    shop: FakePostgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "schema_timeout", 31_536_000)
    repository = await _initialized(shop)

    await repository.get_tables(force_refresh=True)

    # statement_timeout is a 32-bit number of milliseconds
    assert shop.statements[0].startswith("SET LOCAL statement_timeout = 2147483647; ")


@pytest.mark.asyncio
async def test_the_tables_that_0_2_5_cached_are_read_again(shop: FakePostgres) -> None:
    # 0.2.5 cached sizes on disk as version 2.1: they are not mixed with the estimates
    repository = PostgreSQLRepository(POSTGRES_URL, schema_name="sales")
    cache = repository._get_tables_cache_path("sales")
    cached = TableInfo(
        name="orders", schema="sales", columns=[], primary_keys=[], foreign_keys=[], indexes=[], size_bytes=8241152
    )
    cache.write_bytes(
        pickle.dumps(
            {
                "tables": [cached],
                "created_at": datetime.now(),
                "schema_name": "sales",
                "table_count": 1,
                "version": "2.1",
            }
        )
    )

    tables = await repository.get_tables()

    assert [table.size_bytes for table in tables] == [8192]
    assert [statement for statement in shop.statements if "WITH table_info AS" in statement]
    assert pickle.loads(cache.read_bytes())["version"] == "2.2"  # noqa: S301 - the file the repository wrote


@pytest.mark.asyncio
async def test_connect_raises_the_schema_timeout_as_a_service_initialization_error(shop: FakePostgres) -> None:
    shop.errors["WITH table_info AS"] = FakeServerError("57014", STATEMENT_TIMEOUT)

    with pytest.raises(QueryGenerationException) as raised:
        await create_and_initialize_service(
            POSTGRES_URL,
            ai_provider=MockAIProvider(),
            embedding_provider=MockEmbeddingProvider(),
            schema_name="sales",
        )

    assert str(raised.value) == (
        "Service initialization failed: Schema initialization failed: Failed to get tables: "
        f"reading the schema stopped after 60 s (NLP2SQL_SCHEMA_TIMEOUT): {STATEMENT_TIMEOUT}. {ADVICE}"
    )
    assert isinstance(raised.value.__cause__, SchemaException)


# ── Redshift ───────────────────────────────────────────────────────────


@pytest.fixture
def warehouse(monkeypatch: pytest.MonkeyPatch, caches: Path) -> FakePostgres:
    fake = FakePostgres(rows=[CATALOG_ROW])
    monkeypatch.setattr(psycopg2, "connect", fake.connect)
    return fake


@pytest.mark.asyncio
async def test_redshift_sets_the_schema_timeout_before_each_schema_read(warehouse: FakePostgres) -> None:
    repository = RedshiftRepository(REDSHIFT_URL)

    await repository.get_tables(force_refresh=True)
    await repository.get_table_info("orders")
    await repository.get_table_sample_data("orders")

    # An execute of its own: several statements in one were never tested on a cluster
    assert warehouse.statements[0] == "SELECT 1"
    reads, sample = warehouse.statements[1:-1], warehouse.statements[-1]
    assert reads[0::2] == [SET_TIMEOUT] * (len(reads) // 2)
    assert all(not statement.startswith("SET") for statement in reads[1::2])
    assert sample == 'SELECT * FROM "public"."orders" LIMIT %s'
    assert not [statement for statement in warehouse.statements if "lock_timeout" in statement]


def _probes(fake: FakePostgres) -> list[str]:
    return [statement.split(" FROM ")[1].split()[0] for statement in fake.statements if "COUNT(*) as cnt" in statement]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("words", "seconds_per_call"),
    [(STATEMENT_TIMEOUT, 0.0), (CANCELED, 61.0)],
    ids=["postgres-words", "redshift-words"],
)
async def test_a_redshift_probe_stopped_by_the_limit_fails_initialize(
    warehouse: FakePostgres, monkeypatch: pytest.MonkeyPatch, words: str, seconds_per_call: float
) -> None:
    # information_schema lists tables here, but none of an external or datashare schema:
    # read in place of svv_tables, it could leave tables out with no error
    monkeypatch.setattr("nlp2sql.adapters.redshift_adapter.time", _clock(seconds_per_call))
    warehouse.errors["FROM svv_tables"] = FakeServerError("57014", words)
    repository = RedshiftRepository(REDSHIFT_URL)

    with pytest.raises(SchemaException) as raised:
        await repository.initialize()

    assert str(raised.value) == (
        "Database initialization failed: reading the schema stopped after 60 s (NLP2SQL_SCHEMA_TIMEOUT): "
        f"{words}. {ADVICE}"
    )
    assert isinstance(raised.value.__cause__, SchemaException)
    # svv_all_tables lists what svv_tables does, and more: it would stop at the same limit
    assert _probes(warehouse) == ["svv_tables"]
    assert not repository._initialized


@pytest.mark.asyncio
async def test_a_redshift_probe_stopped_by_a_limit_nlp2sql_did_not_set_fails_initialize(
    warehouse: FakePostgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    # NLP2SQL_SCHEMA_TIMEOUT=0: nlp2sql sets no limit, and the role's own stops the probe
    monkeypatch.setattr(settings, "schema_timeout", 0)
    warehouse.errors["FROM svv_tables"] = FakeServerError("57014", STATEMENT_TIMEOUT)

    with pytest.raises(SchemaException) as raised:
        await RedshiftRepository(REDSHIFT_URL).initialize()

    assert not [statement for statement in warehouse.statements if "SET" in statement]
    assert str(raised.value) == (
        "Database initialization failed: reading the schema stopped at a statement_timeout of the server, "
        f"the database, the role or the connection (not set by nlp2sql): {STATEMENT_TIMEOUT}"
    )
    assert _probes(warehouse) == ["svv_tables"]


@pytest.mark.asyncio
async def test_a_redshift_probe_stopped_by_the_limit_fails_connect(
    monkeypatch: pytest.MonkeyPatch, caches: Path
) -> None:
    fake = FakePostgres(rows=[CATALOG_ROW])
    fake.errors["svv_tables"] = FakeServerError("57014", STATEMENT_TIMEOUT)
    monkeypatch.setattr(psycopg2, "connect", fake.connect)

    with pytest.raises(QueryGenerationException) as raised:
        await create_and_initialize_service(
            REDSHIFT_URL, ai_provider=MockAIProvider(), embedding_provider=MockEmbeddingProvider()
        )

    assert str(raised.value) == (
        "Service initialization failed: Database initialization failed: reading the schema stopped after 60 s "
        f"(NLP2SQL_SCHEMA_TIMEOUT): {STATEMENT_TIMEOUT}. {ADVICE}"
    )
    assert _probes(fake) == ["svv_tables"]
    assert not [statement for statement in fake.statements if "LEFT JOIN" in statement]


@pytest.mark.asyncio
async def test_a_redshift_probe_that_fails_another_way_still_falls_through(
    warehouse: FakePostgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Redshift's words before the limit are another user's cancel, not the limit: as in 0.2.5,
    # the next view is tried
    monkeypatch.setattr("nlp2sql.adapters.redshift_adapter.time", _clock(1.0))
    warehouse.errors["FROM svv_tables"] = FakeServerError("57014", CANCELED)
    repository = RedshiftRepository(REDSHIFT_URL)

    await repository.initialize()

    assert _probes(warehouse) == ["svv_tables", "svv_all_tables"]
    assert repository._table_view == "svv_all_tables"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("words", "seconds_per_call"),
    [(STATEMENT_TIMEOUT, 0.0), (CANCELED, 61.0)],
    ids=["postgres-words", "redshift-words"],
)
async def test_a_redshift_read_of_the_tables_stopped_by_the_limit_is_not_read_from_information_schema(
    warehouse: FakePostgres, monkeypatch: pytest.MonkeyPatch, words: str, seconds_per_call: float
) -> None:
    repository = RedshiftRepository(REDSHIFT_URL)
    await repository.initialize()
    assert repository._table_view == "svv_tables"
    # Redshift's words count as the limit's when the read lasted the limit
    monkeypatch.setattr("nlp2sql.adapters.redshift_adapter.time", _clock(seconds_per_call))
    warehouse.errors["svv_tables"] = FakeServerError("57014", words)

    with pytest.raises(SchemaException) as raised:
        await repository.get_tables(force_refresh=True)

    assert str(raised.value) == (
        f"Failed to get tables: reading the schema stopped after 60 s (NLP2SQL_SCHEMA_TIMEOUT): {words}. {ADVICE}"
    )
    # information_schema lists no external table: read in place of svv_tables, it would hide
    # the error behind fewer tables, cached for a day
    assert not [statement for statement in warehouse.statements if "FROM information_schema.tables t" in statement]
    assert not repository._tables_cache_file("public").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seconds_per_call", "error"),
    [
        (61.0, f"reading the schema stopped after 60 s (NLP2SQL_SCHEMA_TIMEOUT): {CANCELED}. {ADVICE}"),
        # A cancel before the limit is another user's: its words, as before
        (1.0, f"{CANCELED}\n"),
    ],
    ids=["at-the-limit", "before-the-limit"],
)
async def test_a_redshift_table_read_canceled_names_the_limit_only_at_the_limit(
    warehouse: FakePostgres, monkeypatch: pytest.MonkeyPatch, seconds_per_call: float, error: str
) -> None:
    repository = RedshiftRepository(REDSHIFT_URL)
    await repository.initialize()
    monkeypatch.setattr("nlp2sql.adapters.redshift_adapter.time", _clock(seconds_per_call))
    warehouse.errors["svv_tables"] = FakeServerError("57014", CANCELED)

    with pytest.raises(SchemaException) as raised:
        await repository.get_table_info("orders")

    assert str(raised.value) == f"Failed to get table info: {error}"
