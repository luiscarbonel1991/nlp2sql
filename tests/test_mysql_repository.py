"""The MySQL repository without a server: what it reads from the URL and asks of the driver.

The driver is a fake that records the arguments of connect() and the statements, so these
run where PyMySQL is not installed. tests/test_mysql_repository_against_servers.py runs
the same repository against MySQL and MariaDB.
"""

import re
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from nlp2sql.adapters import mysql_repository
from nlp2sql.adapters.mysql_repository import MySQLRepository, parse_mysql_url
from nlp2sql.config.settings import settings
from nlp2sql.core.entities import DatabaseType
from nlp2sql.exceptions import (
    ConfigurationException,
    QueryGenerationException,
    SchemaException,
    SchemaNotFoundException,
    SecurityException,
)
from nlp2sql.factories import RepositoryFactory

URL = "mysql://reader:s3cret@db.example.com/shop"


class FakeResult:
    """PyMySQL's MySQLResult of an unbuffered query: rows are left to read while it is active."""

    def __init__(self) -> None:
        self.unbuffered_active = True


class FakeCursor:
    """A DictCursor, or the ``cursorclass`` asked for: "Cursor", which gives tuples, or
    "SSCursor", which gives tuples too and is unbuffered."""

    def __init__(self, driver: "FakeDriver", cursorclass: str | None = None) -> None:
        self.driver = driver
        self.cursorclass = cursorclass
        self.description = (("n",),)
        self._rows: list[dict[str, Any] | tuple[Any, ...]] = []
        self._read = 0
        self._result: FakeResult | None = None

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, query: str, args: object = None) -> None:
        self.driver.statements.append(query)
        self.driver.sessions[-1].append(query)
        for text, error in self.driver.errors.items():
            if text in query:
                raise error
        if "SCHEMATA" in query:
            self._rows = [{"name": name} for name in self.driver.schemata]
        elif "VERSION()" in query:
            self._rows = [{"version": self.driver.version}]
        else:
            # The server sends no more rows than the LIMIT that ends the query, unless it
            # reads that LIMIT as part of a comment
            limit = None if self.driver.limit_ignored else re.search(r" LIMIT (\d+)$", query)
            self._rows = self.driver.rows[: int(limit.group(1)) if limit else None]
        if self._rows:
            pairs = [list(row.items()) if isinstance(row, dict) else row for row in self._rows]
            self.description = tuple((name,) for name, _ in pairs[0])
            as_dicts = self.cursorclass in (None, "DictCursor")
            self._rows = [dict(row) if as_dicts else tuple(value for _, value in row) for row in pairs]
        self._read = 0
        if self.cursorclass == "SSCursor":
            self._result = FakeResult()

    def fetchall(self) -> list[dict[str, Any] | tuple[Any, ...]]:
        self.driver.fetches.append("all")
        return self._rows

    def fetchmany(self, size: int) -> list[dict[str, Any] | tuple[Any, ...]] | tuple[()]:
        self.driver.fetches.append(size)
        if self.driver.fetch_error is not None:
            raise self.driver.fetch_error
        if self.driver.end_error is not None and self._read == len(self._rows):
            raise self.driver.end_error
        batch = self._rows[self._read : self._read + size]
        self._read += len(batch)
        # Fewer rows than asked: the end of the result was read
        if len(batch) < size:
            self._result.unbuffered_active = False
        # As PyMySQL's SSCursor: () when there are no rows
        return batch or ()

    def close(self) -> None:
        if self._result is None:
            return
        # PyMySQL's SSCursor.close() reads every row left while the result is active
        self.driver.closed_active.append(self._result.unbuffered_active)
        if self._result.unbuffered_active:
            if self.driver.close_error is not None:
                raise self.driver.close_error
            self.driver.drained.append(len(self._rows) - self._read)
            self._read = len(self._rows)
            self._result.unbuffered_active = False


class FakeDriver:
    """Stands in for the pymysql module."""

    def __init__(self, version: str = "8.4.13") -> None:
        self.version = version
        self.connections: list[dict[str, Any]] = []
        self.statements: list[str] = []
        # The statements of each connection
        self.sessions: list[list[str]] = []
        # Raised by a statement that contains the key, as a server error
        self.errors: dict[str, Exception] = {}
        # The databases of information_schema.SCHEMATA
        self.schemata: list[str] = []
        self.cursors = SimpleNamespace(Cursor="Cursor", DictCursor="DictCursor", SSCursor="SSCursor")
        # The rows of any other query, whatever LIMIT it has. A row whose columns share a
        # name is a list of (name, value) pairs
        self.rows: list[dict[str, Any] | list[tuple[str, Any]]] = [{"n": 1}]
        # Raised by fetchmany(), as PyMySQL raises a broken connection's error; by an
        # unbuffered cursor's close() when it reads the rest of the result; and by close()
        # of the connection
        self.fetch_error: Exception | None = None
        self.close_error: Exception | None = None
        # Raised by a fetchmany() that would read the end of the result
        self.end_error: Exception | None = None
        # The server sends every row, whatever LIMIT ends the query
        self.limit_ignored = False
        self.connection_close_error: Exception | None = None
        # The cursor class asked for, None for the connection's own (DictCursor), and the cursor
        self.cursor_classes: list[str | None] = []
        self.opened: list[FakeCursor] = []
        # The size of each fetchmany(), "all" for fetchall()
        self.fetches: list[int | str] = []
        # For each unbuffered cursor closed: whether rows were left to read, and how many it read
        self.closed_active: list[bool] = []
        self.drained: list[int] = []
        self.closed_connections = 0

    def connect(self, **kwargs: Any) -> SimpleNamespace:  # noqa: ANN401 - mirrors pymysql.connect
        self.connections.append(kwargs)
        self.sessions.append([])
        return SimpleNamespace(cursor=self._cursor, close=self._close)

    def _cursor(self, cursorclass: str | None = None) -> FakeCursor:
        self.cursor_classes.append(cursorclass)
        self.opened.append(FakeCursor(self, cursorclass))
        return self.opened[-1]

    def _close(self) -> None:
        self.closed_connections += 1
        if self.connection_close_error is not None:
            raise self.connection_close_error


@pytest.fixture
def driver(monkeypatch: pytest.MonkeyPatch) -> FakeDriver:
    fake = FakeDriver()
    monkeypatch.setattr(mysql_repository, "_load_driver", lambda: fake)
    # The default time limits, whatever the environment of the test run sets
    monkeypatch.setattr(settings, "connect_timeout", 10)
    monkeypatch.setattr(settings, "schema_timeout", 60)
    return fake


@pytest.mark.parametrize("scheme", ["mysql", "mysql+pymysql", "mariadb", "MySQL"])
def test_reads_host_user_and_database_from_every_mysql_scheme(scheme: str) -> None:
    params = parse_mysql_url(f"{scheme}://reader:p%40ss%2Fword@db.example.com:3307/shop")

    assert params == {
        "host": "db.example.com",
        "port": 3307,
        "user": "reader",
        "password": "p@ss/word",
        "database": "shop",
        "charset": "utf8mb4",
    }


def test_port_defaults_to_3306() -> None:
    assert parse_mysql_url("mysql://reader@db.example.com/shop")["port"] == 3306  # noqa: PLR2004


def test_tls_and_timeout_parameters_reach_the_driver_with_their_types() -> None:
    params = parse_mysql_url(f"{URL}?ssl_ca=/etc/ssl/ca.pem&ssl_verify_identity=true&connect_timeout=5")

    assert params["ssl_ca"] == "/etc/ssl/ca.pem"
    assert params["ssl_verify_identity"] is True
    assert params["connect_timeout"] == 5  # noqa: PLR2004


@pytest.mark.parametrize("parameter", ["local_infile", "init_command", "read_default_file", "client_flag", "sslmode"])
def test_refuses_a_url_parameter_outside_the_list(parameter: str) -> None:
    with pytest.raises(ConfigurationException, match=f"'{parameter}' is not supported") as error:
        parse_mysql_url(f"{URL}?{parameter}=sentinel-value")

    assert "sentinel-value" not in str(error.value)
    assert "s3cret" not in str(error.value)


def test_refuses_a_parameter_value_it_cannot_read_without_repeating_it() -> None:
    with pytest.raises(ConfigurationException, match="'ssl_disabled' has a value") as error:
        parse_mysql_url(f"{URL}?ssl_disabled=sentinel-value")

    assert "sentinel-value" not in str(error.value)


@pytest.mark.parametrize(
    ("schema_name", "database"),
    [("public", "shop"), ("", "shop"), ("analytics", "analytics")],
    ids=["default-is-the-url-database", "empty-is-the-url-database", "another-database"],
)
def test_the_schema_is_a_database(driver: FakeDriver, schema_name: str, database: str) -> None:
    repository = MySQLRepository(URL, schema_name)

    repository._get_connection()

    assert repository.schema_name == database
    assert driver.connections[-1]["database"] == database


def test_a_url_without_a_database_is_refused(driver: FakeDriver) -> None:
    with pytest.raises(ConfigurationException, match="names no database") as error:
        MySQLRepository("mysql://reader:s3cret@db.example.com")

    assert "s3cret" not in str(error.value)


def test_every_connection_is_read_only_and_runs_one_statement(driver: FakeDriver) -> None:
    MySQLRepository(URL)._get_connection()

    connection = driver.connections[-1]
    assert connection["init_command"] == "SET SESSION TRANSACTION READ ONLY"
    assert connection["client_flag"] == 0  # no CLIENT.MULTI_STATEMENTS
    assert connection["local_infile"] is False
    assert connection["autocommit"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version", "timeout_statement"),
    [
        ("8.4.13", "SET SESSION max_execution_time = 7000"),
        ("11.4.13-MariaDB-ubu2404", "SET SESSION max_statement_time = 7"),
    ],
    ids=["mysql-milliseconds", "mariadb-seconds"],
)
async def test_statement_timeout_uses_the_variable_of_the_server(
    driver: FakeDriver, version: str, timeout_statement: str
) -> None:
    driver.version = version
    repository = MySQLRepository(URL)

    result = await repository.execute_query("SELECT COUNT(*) AS n FROM users", limit=10, timeout_seconds=7)

    assert driver.statements[-2:] == [timeout_statement, "SELECT COUNT(*) AS n FROM users LIMIT 11"]
    # The client gives up a little after the server should have
    assert driver.connections[-1]["read_timeout"] == 12  # noqa: PLR2004
    assert result["results"] == [{"n": 1}]
    assert result["columns"] == ["n"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sql",
    ["SELECT 1 /*! UNION SELECT 2 */", "SELECT load_file('/etc/passwd')", "SELECT 1 INTO OUTFILE '/tmp/x'"],
    ids=["executable-comment", "load_file", "into-outfile"],
)
async def test_a_query_the_mysql_check_rejects_never_reaches_the_server(driver: FakeDriver, sql: str) -> None:
    repository = MySQLRepository(URL)
    await repository.initialize()
    sent_before = list(driver.statements)

    with pytest.raises(SecurityException, match="Query rejected"):
        await repository.execute_query(sql)

    assert driver.statements == sent_before


@pytest.mark.asyncio
@pytest.mark.parametrize("charset", ["sjis", "UJIS"])
async def test_a_yen_sign_is_read_as_the_backslash_the_server_gets(driver: FakeDriver, charset: str) -> None:
    sql = "SELECT '\u00a5' AS sign, 'a' AS note"

    with pytest.raises(SecurityException, match="ambiguous"):
        await MySQLRepository(f"{URL}?charset={charset}").execute_query(sql)

    assert (await MySQLRepository(URL).execute_query(sql))["executed_sql"] == f"{sql} LIMIT 1001"


def test_missing_driver_says_how_to_install_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pymysql", None)

    with pytest.raises(ImportError, match=r"pip install 'nlp2sql\[mysql\]'"):
        MySQLRepository(URL)


@pytest.mark.asyncio
async def test_sign_in_that_needs_cryptography_says_which_extra_installs_it(driver: FakeDriver) -> None:
    def connect(**kwargs: object) -> None:
        # What PyMySQL raises for MySQL 8's default sign-in over a connection without TLS
        raise RuntimeError("'cryptography' package is required for sha256_password or caching_sha2_password")

    driver.connect = connect

    with pytest.raises(SchemaException, match=r"pip install 'nlp2sql\[mysql\]'"):
        await MySQLRepository(URL).initialize()


class ServerError(Exception):
    """Raised like a PyMySQL error: the server's error number, then its message."""


def _refuse_every_database(driver: FakeDriver, code: int) -> None:
    """Connections that name a database fail with ``code``; the others work."""
    connect = driver.connect

    def refuse(**kwargs: Any) -> SimpleNamespace:  # noqa: ANN401 - mirrors pymysql.connect
        if "database" in kwargs:
            raise ServerError(code, f"database '{kwargs['database']}' refused")
        return connect(**kwargs)

    driver.connect = refuse


@pytest.mark.asyncio
async def test_a_database_that_does_not_exist_is_named_with_the_ones_that_do(driver: FakeDriver) -> None:
    # 1049, Unknown database: what a user with privileges on every database gets (#131)
    driver.schemata = ["analytics", "information_schema", "mysql", "performance_schema", "shop", "sys"]
    _refuse_every_database(driver, 1049)

    with pytest.raises(SchemaNotFoundException) as raised:
        await MySQLRepository(URL, schema_name="nope").initialize()

    assert str(raised.value) == (
        "Schema 'nope' does not exist on this server (in MySQL and MariaDB a schema is a database). "
        "Available schemas: analytics, shop"
    )
    assert raised.value.details == {"schema": "nope", "available_schemas": ["analytics", "shop"]}
    # Listed on a connection that names no database, read-only like the others
    assert "database" not in driver.connections[-1]
    assert driver.connections[-1]["init_command"] == "SET SESSION TRANSACTION READ ONLY"


@pytest.mark.asyncio
async def test_a_database_the_user_cannot_open_may_not_exist_either(driver: FakeDriver) -> None:
    # 1044: the server does not tell a user without privileges whether the database exists
    driver.schemata = ["shop"]
    _refuse_every_database(driver, 1044)

    with pytest.raises(SchemaNotFoundException) as raised:
        await MySQLRepository(URL, schema_name="nope").initialize()

    assert str(raised.value) == (
        "Schema 'nope' does not exist, or user 'reader' has no access to it "
        "(in MySQL and MariaDB a schema is a database). Available schemas: shop"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1049, 1044])
async def test_a_missing_database_is_caught_as_before(driver: FakeDriver, code: int) -> None:
    # 0.2.3 raised SchemaException here, and connect() a QueryGenerationException
    _refuse_every_database(driver, code)

    with pytest.raises(SchemaNotFoundException) as raised:
        await MySQLRepository(URL, schema_name="nope").initialize()

    assert isinstance(raised.value, SchemaException)
    assert isinstance(raised.value, QueryGenerationException)


@pytest.mark.asyncio
async def test_a_missing_database_is_reported_when_the_list_cannot_be_read(driver: FakeDriver) -> None:
    def refuse(**kwargs: Any) -> SimpleNamespace:  # noqa: ANN401 - mirrors pymysql.connect
        if "database" in kwargs:
            raise ServerError(1049, f"Unknown database '{kwargs['database']}'")
        raise ServerError(2013, "Lost connection to server")

    driver.connect = refuse

    with pytest.raises(SchemaNotFoundException) as raised:
        await MySQLRepository(URL, schema_name="nope").initialize()

    assert str(raised.value) == (
        "Schema 'nope' does not exist on this server (in MySQL and MariaDB a schema is a database): "
        "(1049, \"Unknown database 'nope'\")"
    )
    assert raised.value.details == {"schema": "nope"}


@pytest.mark.asyncio
async def test_initialize_connects_once(driver: FakeDriver) -> None:
    repository = MySQLRepository(URL)

    await repository.initialize()
    await repository.initialize()

    assert repository._initialized
    assert driver.statements == ["SELECT VERSION() AS version"]


@pytest.mark.asyncio
async def test_get_tables_raises_for_a_missing_database(driver: FakeDriver) -> None:
    # What connect() reads before any provider call: get_tables() initializes first
    driver.schemata = ["shop"]
    _refuse_every_database(driver, 1049)

    with pytest.raises(SchemaNotFoundException, match=r"Available schemas: shop$"):
        await MySQLRepository(URL, schema_name="nope").get_tables()


@pytest.mark.asyncio
async def test_a_wrong_password_is_reported_as_before(driver: FakeDriver) -> None:
    _refuse_every_database(driver, 1045)

    with pytest.raises(SchemaException, match=r"^Database initialization failed: \(1045, "):
        await MySQLRepository(URL, schema_name="nope").initialize()

    assert not [statement for statement in driver.statements if "SCHEMATA" in statement]


@pytest.mark.parametrize("scheme", ["mysql", "mysql+pymysql", "mariadb"])
def test_factory_builds_the_mysql_repository_for_its_schemes(driver: FakeDriver, scheme: str) -> None:
    url = f"{scheme}://reader:s3cret@db.example.com/shop"

    assert RepositoryFactory.unsupported_url_reason(url) is None
    assert RepositoryFactory.is_registered(DatabaseType.MYSQL)
    assert isinstance(RepositoryFactory.create(url), MySQLRepository)


# ── The row cap (#160) ─────────────────────────────────────────────────

NUMBERS = [{"n": n} for n in range(1, 2501)]
# The largest LIMIT MySQL takes: the query has its own, so none is appended
NOT_APPENDED = "SELECT n FROM numbers LIMIT 18446744073709551615"


@pytest.fixture
def numbers(driver: FakeDriver) -> FakeDriver:
    driver.rows = NUMBERS
    return driver


async def _initialized(driver: FakeDriver) -> MySQLRepository:
    """A repository past initialize(), whose own query is left out of what the driver saw."""
    repository = MySQLRepository(URL)
    await repository.initialize()
    driver.cursor_classes.clear()
    driver.fetches.clear()
    driver.closed_connections = 0
    return repository


@pytest.mark.asyncio
async def test_reads_the_cap_and_one_more_row_on_an_unbuffered_cursor(numbers: FakeDriver) -> None:
    repository = await _initialized(numbers)

    result = await repository.execute_query("SELECT n FROM numbers ORDER BY n", limit=1000)

    assert result["executed_sql"] == "SELECT n FROM numbers ORDER BY n LIMIT 1001"
    assert result["results"] == NUMBERS[:1000]
    assert (result["row_count"], result["truncated"], result["row_limit"]) == (1000, True, 1000)
    # The timeout is set on the buffered cursor, before the unbuffered one runs anything
    assert numbers.cursor_classes == [None, "SSCursor"]
    # The server sent 1001 rows, all read: one more fetch reads the end of the result
    assert numbers.fetches == [1001, 1]
    assert numbers.closed_active == [False]
    assert numbers.drained == []
    assert numbers.closed_connections == 1


@pytest.mark.asyncio
async def test_rows_past_an_appended_limit_the_server_did_not_apply_are_not_read(numbers: FakeDriver) -> None:
    # As when the server reads the LIMIT as part of a comment: every row comes
    numbers.limit_ignored = True
    repository = await _initialized(numbers)

    result = await repository.execute_query("SELECT n FROM numbers", limit=1000)

    assert result["executed_sql"] == "SELECT n FROM numbers LIMIT 1001"
    assert (result["row_count"], result["truncated"]) == (1000, True)
    # The fetch after the LIMIT's rows got a row, not the end: the 1498 rows left are not read
    assert numbers.fetches == [1001, 1]
    assert numbers.closed_active == [False]
    assert numbers.drained == []
    assert numbers.closed_connections == 1


@pytest.mark.asyncio
async def test_rows_past_the_cap_are_not_read_when_no_limit_was_appended(numbers: FakeDriver) -> None:
    repository = await _initialized(numbers)

    result = await repository.execute_query(NOT_APPENDED, limit=1000)

    assert result["executed_sql"] == NOT_APPENDED
    assert (result["row_count"], result["truncated"]) == (1000, True)
    assert numbers.fetches == [1001]
    # The 1499 rows left are not read: the result is marked finished before close()
    assert numbers.closed_active == [False]
    assert numbers.drained == []
    assert numbers.closed_connections == 1


@pytest.mark.asyncio
async def test_a_result_of_exactly_the_cap_is_not_truncated(numbers: FakeDriver) -> None:
    numbers.rows = NUMBERS[:1000]

    result = await MySQLRepository(URL).execute_query("SELECT n FROM numbers", limit=1000)

    assert (result["row_count"], result["truncated"]) == (1000, False)
    # fetchmany() read the end of the result: nothing is left for close()
    assert numbers.closed_active == [False]


@pytest.mark.asyncio
async def test_no_rows(numbers: FakeDriver) -> None:
    numbers.rows = []

    result = await MySQLRepository(URL).execute_query("SELECT n FROM numbers WHERE n < 0")

    assert result["results"] == []
    assert (result["row_count"], result["truncated"], result["row_limit"]) == (0, False, 1000)


@pytest.mark.asyncio
async def test_no_cap_reads_every_row_on_a_buffered_cursor(numbers: FakeDriver) -> None:
    sql = "SELECT n FROM numbers; # every row"
    repository = await _initialized(numbers)

    result = await repository.execute_query(sql, limit=None)

    assert result["executed_sql"] == sql
    assert numbers.statements[-1] == sql
    assert (result["row_count"], result["truncated"], result["row_limit"]) == (2500, False, None)
    assert "SSCursor" not in numbers.cursor_classes
    assert numbers.fetches == ["all"]


@pytest.mark.asyncio
async def test_a_broken_connection_while_reading_keeps_its_error(numbers: FakeDriver) -> None:
    repository = await _initialized(numbers)
    numbers.fetch_error = ServerError(2013, "Lost connection to MySQL server during query (timed out)")

    with pytest.raises(SchemaException) as raised:
        await repository.execute_query("SELECT n FROM numbers", timeout_seconds=7)

    # #161's error for the client's own timeout, not an error of the cleanup
    assert str(raised.value).startswith(
        "Query execution failed: stopped waiting after 12 s, because the server did not finish its answer or stop "
        "the query at the 7 s statement timeout: (2013, "
    )
    # The rest of a broken connection's result is not read, now or when it is garbage-collected
    assert numbers.closed_active == [False]
    assert numbers.opened[-1]._result.unbuffered_active is False
    assert numbers.closed_connections == 1
    # The SQL that ran, with the LIMIT added to it, goes with the error
    assert raised.value.details == {"executed_sql": "SELECT n FROM numbers LIMIT 1001"}


@pytest.mark.asyncio
async def test_a_connection_that_breaks_at_the_end_of_the_result_keeps_the_rows(numbers: FakeDriver) -> None:
    repository = await _initialized(numbers)
    # What PyMySQL raises when the connection breaks while it reads the end, and when it is
    # closed twice
    numbers.end_error = ServerError(2013, "Lost connection to MySQL server during query")
    numbers.connection_close_error = ServerError(0, "Already closed")

    result = await repository.execute_query("SELECT n FROM numbers", limit=1000)

    assert (result["row_count"], result["truncated"]) == (1000, True)
    assert numbers.fetches == [1001, 1]
    assert numbers.drained == []
    # Or PyMySQL would try to read the rest again when the result is garbage-collected
    assert numbers.opened[-1]._result.unbuffered_active is False
    assert numbers.closed_connections == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "error"), [(0, ValueError), (-1, ValueError), (2.5, TypeError), ("all", TypeError)])
async def test_a_limit_below_1_or_not_a_number_is_refused_before_connecting(
    driver: FakeDriver, limit: object, error: type[Exception]
) -> None:
    with pytest.raises(error, match=r"^limit must be"):
        await MySQLRepository(URL).execute_query("SELECT n FROM numbers", limit=limit)

    assert driver.connections == []


# ── NLP2SQL_CONNECT_TIMEOUT and NLP2SQL_SCHEMA_TIMEOUT (#164) ────────────

MYSQL, MARIADB = "8.4.13", "11.4.13-MariaDB-ubu2404"
# The statement limit stops a read; lock_wait_timeout is a backstop, 5 s later
SCHEMA_LIMITS = {
    MYSQL: "lock_wait_timeout = 65, max_execution_time = 60000",
    MARIADB: "lock_wait_timeout = 65, max_statement_time = 60",
}
ADVICE = (
    "Another session may hold a lock on a table of the schema (such as a migration or an open transaction), "
    "or the catalog is slow to read: set NLP2SQL_SCHEMA_TIMEOUT to more seconds, or to 0 for no limit."
)
LOCK_WAIT = ServerError(1205, "Lock wait timeout exceeded; try restarting transaction")
# PyMySQL's words over TLS, which both servers use by default (#189)
TIMED_OUT = ServerError(2013, "Lost connection to MySQL server during query (The read operation timed out)")


@pytest.mark.asyncio
async def test_connections_stop_waiting_unless_the_url_says_otherwise(driver: FakeDriver) -> None:
    await MySQLRepository(URL).initialize()
    # The connect timeout on every connection; a schema read's client waits 5 s past its limit
    assert (driver.connections[-1]["connect_timeout"], driver.connections[-1]["read_timeout"]) == (10, 65)

    await MySQLRepository(f"{URL}?connect_timeout=3&read_timeout=20").initialize()
    assert (driver.connections[-1]["connect_timeout"], driver.connections[-1]["read_timeout"]) == (3, 20)

    await MySQLRepository(URL).execute_query("SELECT 1 AS n", timeout_seconds=7)
    # A query keeps its own limit
    assert (driver.connections[-1]["connect_timeout"], driver.connections[-1]["read_timeout"]) == (10, 12)


@pytest.mark.asyncio
async def test_a_timeout_of_0_passes_none(driver: FakeDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    driver.rows = []
    await MySQLRepository(URL).initialize()
    assert driver.connections[-1]["read_timeout"] == 65  # noqa: PLR2004 - the default, as above
    monkeypatch.setattr(settings, "connect_timeout", 0)
    monkeypatch.setattr(settings, "schema_timeout", 0)
    driver.connections.clear()
    driver.sessions.clear()
    repository = MySQLRepository(URL)

    await repository.initialize()
    await repository.get_tables(force_refresh=True)

    # PyMySQL's own connect timeout (10 s) and no read timeout, and no limit set, as in 0.2.5
    assert all("connect_timeout" not in kwargs and "read_timeout" not in kwargs for kwargs in driver.connections)
    assert driver.sessions[1][0] == "SET SESSION information_schema_stats_expiry = 0"


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [MYSQL, MARIADB], ids=["mysql", "mariadb"])
async def test_every_schema_read_after_initialize_sets_the_session_limits(driver: FakeDriver, version: str) -> None:
    driver.version = version
    driver.rows = []
    repository = MySQLRepository(URL)

    await repository.initialize()
    await repository.get_tables(force_refresh=True)
    await repository.search_tables("ord")
    await repository.get_related_tables("orders")
    with pytest.raises(SchemaException, match="not found"):
        await repository.get_table_info("orders")
    with pytest.raises(IndexError):
        # No row, here: the read is what counts
        await repository.get_schema_metadata()
    await repository.get_table_sample_data("orders")

    # initialize() learns which server it is first: it sets nothing
    assert driver.sessions[0] == ["SELECT VERSION() AS version"]
    limits = SCHEMA_LIMITS[version]
    bulk = (
        f"SET SESSION {limits}" if version == MARIADB else f"SET SESSION information_schema_stats_expiry = 0, {limits}"
    )
    reads, sample = driver.sessions[1:-1], driver.sessions[-1]
    assert [session[0] for session in reads] == [bulk, bulk, f"SET SESSION {limits}", bulk, f"SET SESSION {limits}"]
    assert all(kwargs["read_timeout"] == 65 for kwargs in driver.connections[:-1])  # noqa: PLR2004
    # The sample rows are not a schema read
    assert sample == ["SELECT * FROM `shop`.`orders` LIMIT %s"]
    assert "read_timeout" not in driver.connections[-1]


AT_THE_LIMIT = "reading the schema stopped after 60 s (NLP2SQL_SCHEMA_TIMEOUT)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version", "error", "stopped"),
    [
        (
            MYSQL,
            LOCK_WAIT,
            # lock_wait_timeout, the backstop, comes 5 s after the limit
            "reading the schema stopped after 65 s, because the server did not stop it at the 60 s of "
            "NLP2SQL_SCHEMA_TIMEOUT",
        ),
        (
            MYSQL,
            ServerError(3024, "Query execution was interrupted, maximum statement execution time exceeded"),
            AT_THE_LIMIT,
        ),
        (MARIADB, ServerError(1969, "Query execution was interrupted (max_statement_time exceeded)"), AT_THE_LIMIT),
    ],
    ids=["lock-wait", "max-execution-time", "max-statement-time"],
)
async def test_a_read_stopped_by_the_schema_timeout_names_it(
    driver: FakeDriver, version: str, error: ServerError, stopped: str
) -> None:
    driver.version = version
    repository = await _initialized(driver)
    driver.errors["information_schema.TABLES"] = error

    with pytest.raises(SchemaException) as tables:
        await repository.get_tables(force_refresh=True)
    with pytest.raises(SchemaException) as metadata:
        await repository.get_schema_metadata()

    for raised, prefix in ((tables, "Failed to get tables"), (metadata, "Failed to get schema metadata")):
        assert str(raised.value) == f"{prefix}: {stopped}: {error!s}. {ADVICE}"
        assert raised.value.__cause__.__cause__ is error


@pytest.mark.asyncio
async def test_a_limit_nlp2sql_did_not_set_is_named_as_the_servers(
    driver: FakeDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "schema_timeout", 0)
    repository = await _initialized(driver)
    driver.errors["information_schema.TABLES"] = LOCK_WAIT

    with pytest.raises(SchemaException) as raised:
        await repository.get_tables(force_refresh=True)

    assert str(raised.value) == (
        f"Failed to get tables: reading the schema stopped at the server's lock_wait_timeout (not set by nlp2sql): "
        f"{LOCK_WAIT!s}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "message"),
    [
        (
            URL,
            "stopped waiting after 65 s, because the server did not finish its answer or stop the statement at the "
            f"60 s of NLP2SQL_SCHEMA_TIMEOUT: {TIMED_OUT!s}. The server, or a pooler or proxy in front of it, may have "
            "stopped answering; if the catalog is only slow to read, set NLP2SQL_SCHEMA_TIMEOUT to more seconds, or "
            "to 0 for no limit.",
        ),
        (
            f"{URL}?read_timeout=20",
            f"reading the schema stopped at the read_timeout of the URL (not set by nlp2sql): {TIMED_OUT!s}",
        ),
    ],
    ids=["nlp2sqls-read-timeout", "the-urls-read-timeout"],
)
async def test_a_read_the_client_stopped_waiting_for_names_whose_limit_it_was(
    driver: FakeDriver, url: str, message: str
) -> None:
    repository = MySQLRepository(url)
    await repository.initialize()
    driver.errors["information_schema.TABLES"] = TIMED_OUT

    with pytest.raises(SchemaException) as raised:
        await repository.get_tables(force_refresh=True)

    assert str(raised.value) == f"Failed to get tables: {message}"

    # A connection lost for another reason keeps its words
    lost = ServerError(2013, "Lost connection to MySQL server during query")
    driver.errors["information_schema.TABLES"] = lost
    with pytest.raises(SchemaException) as raised:
        await repository.get_tables(force_refresh=True)
    assert str(raised.value) == f"Failed to get tables: {lost!s}"
    assert raised.value.__cause__ is lost

    # So does a timeout before initialize(): nlp2sql has set no limit on the server yet, and
    # the handshake or the first query timed out, as a connection does
    driver.errors = {"VERSION()": TIMED_OUT}
    with pytest.raises(SchemaException) as raised:
        await MySQLRepository(url).initialize()
    assert str(raised.value) == f"Database initialization failed: {TIMED_OUT!s}"
