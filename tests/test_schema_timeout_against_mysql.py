"""The time limits of reading the schema, against the docker MySQL and MariaDB (#164).

Measured on 0.2.5: a schema read waited for a metadata lock as long as the server's
lock_wait_timeout, a year on MySQL 8.4 and a day on MariaDB 11.4, and a server that
accepted the connection and never answered hung initialize() for good. Every schema read
after initialize() now sets max_execution_time (MySQL) or max_statement_time (MariaDB) to
NLP2SQL_SCHEMA_TIMEOUT, and lock_wait_timeout to 5 seconds more as a backstop, and its
client stops waiting 5 seconds later.

A read waits when a statement holds an exclusive metadata lock on a table: RENAME TABLE
of two tables holds it on the one whose name comes first while it waits for the other.
LOCK TABLES ... WRITE and an ALTER TABLE queued behind an open transaction do not stop a
schema read on either server. The database here is this file's own (it164_*), created as root; every wait is
bounded by asyncio.wait_for, so that a regression fails instead of hanging.
"""

import asyncio
import re
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

import pytest
from conftest import MYSQL_ROOT_PASS, MYSQL_ROOT_USER, require_integration

from nlp2sql.adapters.mysql_repository import MySQLRepository
from nlp2sql.config.settings import settings
from nlp2sql.exceptions import SchemaException

pytestmark = pytest.mark.integration

# Seconds: asyncio.wait_for's bound on a read, and what a read stopped at a 1 s limit stays under
BOUND = 20
PROMPT = 5
ADVICE = (
    "Another session may hold a lock on a table of the schema (such as a migration or an open transaction), "
    "or the catalog is slow to read: set NLP2SQL_SCHEMA_TIMEOUT to more seconds, or to 0 for no limit."
)


@pytest.fixture(autouse=True)
def default_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "schema_timeout", 60)
    monkeypatch.setattr(settings, "connect_timeout", 10)


def _root(url: str, database: str | None = None) -> Any:  # noqa: ANN401 - a PyMySQL connection
    import pymysql

    parts = urlsplit(url)
    try:
        return pymysql.connect(
            host=parts.hostname,
            port=parts.port,
            user=MYSQL_ROOT_USER,
            password=MYSQL_ROOT_PASS,
            database=database,
            autocommit=True,
            connect_timeout=3,
        )
    except pymysql.MySQLError as error:
        message = f"cannot sign in as {MYSQL_ROOT_USER} (NLP2SQL_TEST_MYSQL_ROOT_USER/_PASS): {error.args}"
        if require_integration():
            pytest.fail(f"{message} (NLP2SQL_REQUIRE_INTEGRATION set — refusing to skip)")
        pytest.skip(message)


def _as_root(url: str, *statements: str, database: str | None = None) -> list[tuple]:
    conn = _root(url, database)
    try:
        with conn.cursor() as cursor:
            for statement in statements:
                cursor.execute(statement)
            return list(cursor.fetchall())
    finally:
        conn.close()


@pytest.fixture
def shop(mysql_available: str) -> Iterator[str]:
    """The root URL of database it164_<hex>, with customers, orders and receipts."""
    name = f"it164_{uuid.uuid4().hex[:8]}"
    _as_root(mysql_available, f"CREATE DATABASE `{name}`")
    try:
        _as_root(
            mysql_available,
            "CREATE TABLE customers (id int AUTO_INCREMENT PRIMARY KEY, name varchar(40) NOT NULL)",
            "CREATE TABLE orders (id int AUTO_INCREMENT PRIMARY KEY, customer_id int, total decimal(10, 2) DEFAULT 0, "
            "FOREIGN KEY (customer_id) REFERENCES customers (id))",
            "CREATE TABLE receipts (id int AUTO_INCREMENT PRIMARY KEY, number varchar(20) DEFAULT 'none')",
            "INSERT INTO customers (name) VALUES ('ana'), ('bo')",
            "INSERT INTO orders (customer_id, total) VALUES (1, 10), (2, 20)",
            database=name,
        )
        parts = urlsplit(mysql_available)
        yield f"{parts.scheme}://{MYSQL_ROOT_USER}:{MYSQL_ROOT_PASS}@{parts.hostname}:{parts.port}/{name}"
    finally:
        _as_root(mysql_available, f"DROP DATABASE `{name}`")


@contextmanager
def _orders_locked(url: str) -> Iterator[None]:
    """RENAME TABLE holds an exclusive metadata lock on orders while it waits for receipts.

    The server takes the locks of a statement in the order of their names: the rename gets
    orders' and waits for receipts', which an open transaction that read receipts holds
    until the block ends.
    """
    database = urlsplit(url).path.lstrip("/")
    reader, migration, watcher = _root(url, database), _root(url, database), _root(url)
    waiting = migration.thread_id()

    def rename() -> None:
        try:
            with migration.cursor() as cursor:
                cursor.execute("SET SESSION lock_wait_timeout = 30")
                cursor.execute("RENAME TABLE orders TO orders_old, receipts TO receipts_old")
        except Exception:  # noqa: S110 - the rename may give up: what matters is that it waited
            pass

    thread = threading.Thread(target=rename, daemon=True)
    try:
        with reader.cursor() as cursor:
            cursor.execute("BEGIN")
            cursor.execute("SELECT COUNT(*) FROM receipts")
        thread.start()
        deadline = time.monotonic() + 10
        with watcher.cursor() as cursor:
            while not cursor.execute(
                "SELECT 1 FROM information_schema.PROCESSLIST "
                "WHERE ID = %s AND STATE = 'Waiting for table metadata lock'",
                (waiting,),
            ):
                assert time.monotonic() < deadline, "the rename never waited"
                time.sleep(0.05)
        yield
    finally:
        with reader.cursor() as cursor:
            cursor.execute("ROLLBACK")
        reader.close()
        thread.join(timeout=40)
        migration.close()
        watcher.close()


@pytest.mark.asyncio
async def test_schema_reads_run_under_the_schema_timeout(mysql_available: str) -> None:
    repository = MySQLRepository(mysql_available)
    await repository.initialize()
    mariadb = repository._is_mariadb
    statement_limit = "max_statement_time" if mariadb else "max_execution_time"
    query = f"SELECT @@session.lock_wait_timeout AS lock_wait, @@session.{statement_limit} AS statement_limit"

    read = await asyncio.to_thread(repository._execute_query, query)
    asked = await repository.execute_query(query)

    # The statement limit stops the read; lock_wait_timeout is a backstop, 5 s later
    assert (int(read[0]["lock_wait"]), int(read[0]["statement_limit"])) == (65, 60 if mariadb else 60000)
    # A query keeps the server's lock_wait_timeout: it is not a schema read
    assert int(asked["results"][0]["lock_wait"]) == int(
        _as_root(mysql_available, "SELECT @@global.lock_wait_timeout")[0][0]
    )


@pytest.mark.asyncio
async def test_a_read_behind_a_metadata_lock_stops_at_the_schema_timeout(
    shop: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "schema_timeout", 1)
    repository = MySQLRepository(shop)
    await repository.initialize()

    reads = {
        "get tables": lambda: repository.get_tables(force_refresh=True),
        "get table info": lambda: repository.get_table_info("orders"),
        "get schema metadata": repository.get_schema_metadata,
    }
    errors: dict[str, str] = {}
    with _orders_locked(shop):
        for action, read in reads.items():
            started = time.monotonic()
            with pytest.raises(SchemaException) as raised:
                await asyncio.wait_for(read(), timeout=BOUND)
            errors[action] = str(raised.value)
            assert time.monotonic() - started < PROMPT, action

    # The statement limit stops each read. With lock_wait_timeout first, the servers gave no
    # error and wrong details for the locked table
    stopped = r"reading the schema stopped after 1 s \(NLP2SQL_SCHEMA_TIMEOUT\): \((3024|1969), .+\)\. "
    for action, message in errors.items():
        assert re.fullmatch(f"Failed to {action}: {stopped}{re.escape(ADVICE)}", message), message
    # Once the lock is gone the table is read
    assert [column["name"] for column in (await repository.get_table_info("orders_old")).columns] == [
        "id",
        "customer_id",
        "total",
    ]


@pytest.mark.asyncio
async def test_a_server_that_never_answers_stops_initialize(monkeypatch: pytest.MonkeyPatch) -> None:
    # A local listener that never accepts: the kernel completes the TCP handshake, and the
    # server's greeting never comes. 0.2.5 waited for it without limit. No server is needed
    # here, only PyMySQL
    pytest.importorskip("pymysql")
    monkeypatch.setattr(settings, "schema_timeout", 1)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    repository = MySQLRepository(f"mysql://reader:s3cret@127.0.0.1:{listener.getsockname()[1]}/shop")

    started = time.monotonic()
    try:
        with pytest.raises(SchemaException, match=r"^Database initialization failed: \(2013, "):
            await asyncio.wait_for(repository.initialize(), timeout=BOUND)
    finally:
        listener.close()

    # The client's 6 s: 1 s and the 5 s that a server which stops the read takes to answer
    assert time.monotonic() - started < 8  # noqa: PLR2004
