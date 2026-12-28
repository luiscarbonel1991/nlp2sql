"""A server that keeps the connection open and stops answering is given up (#189).

PostgreSQL's and Redshift's statement_timeout is the server's, so nlp2sql 0.2.6 waited
without limit for a server, a pooler or a proxy that went silent after the login. The client
now stops waiting 5 seconds after the server's limit. The server here is a stand-in that
speaks PostgreSQL's protocol (tests/fakes/silent_servers.py): the driver is the real one, and
no database is needed. tests/test_server_not_answering_against_servers.py puts a relay in
front of the real servers. The limits are a fraction of a second, so nothing waits for long.
"""

import asyncio
import datetime
import gc
import os
import socket
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg2
import pytest
from fakes.silent_servers import STATEMENT_TIMEOUT, FakePostgresServer, server_error
from test_repair_after_timeout import QUESTION, REPAIR_MODE, _service

from nlp2sql.adapters import _client_limit, _timeouts
from nlp2sql.adapters._client_limit import ServerNotAnsweringError, client_limit
from nlp2sql.adapters._timeouts import libpq_schema_limit
from nlp2sql.adapters.default_error_classifier import DefaultErrorClassifier
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.adapters.redshift_adapter import RedshiftRepository
from nlp2sql.adapters.schema_repository_execution_adapter import SchemaRepositoryExecutionAdapter
from nlp2sql.config.settings import settings
from nlp2sql.core.entities import DatabaseType
from nlp2sql.core.statement_timeout import client_timeout_error, names_the_limit, schema_not_answered_error
from nlp2sql.exceptions import SchemaException

# The seconds the client waits past the server's limit, 5 in nlp2sql, and the limit of a query
# that gets no answer
MARGIN = 0.125
LIMIT = 0.125
# A wait that ends at its limit is far below this
PROMPT = 3
BOTH = pytest.mark.parametrize(
    ("repository_class", "scheme"),
    [(PostgreSQLRepository, "postgresql"), (RedshiftRepository, "redshift")],
    ids=["postgres", "redshift"],
)
THREAD = "nlp2sql-client-limit"


@pytest.fixture(autouse=True)
def short_limits(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_timeouts, "CLIENT_TIMEOUT_MARGIN_SECONDS", MARGIN)
    monkeypatch.setattr(settings, "connect_timeout", 10)
    monkeypatch.setattr(settings, "schema_timeout", 1)
    for variable in ("PGCONNECT_TIMEOUT", "PGSERVICE", "PGOPTIONS"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("NLP2SQL_EMBEDDINGS_DIR", str(tmp_path / "embeddings"))


@pytest.fixture(scope="session")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A self-signed certificate and its key, made for this run: sslmode=require checks neither."""
    pytest.importorskip("cryptography")
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    today = datetime.datetime(2026, 1, 1)
    signed = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(today)
        .not_valid_after(today + datetime.timedelta(days=36500))
        .sign(key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    path = tmp_path_factory.mktemp("tls") / "server.pem"
    path.write_bytes(
        signed.public_bytes(pem)
        + key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return path


@pytest.fixture
def server() -> Iterator[FakePostgresServer]:
    fake = FakePostgresServer()
    yield fake
    fake.stop()


@pytest.fixture(params=["plain", "tls"])
def any_server(request: pytest.FixtureRequest) -> Iterator[FakePostgresServer]:
    """A server without and with TLS: the driver reports a closed socket in other words over TLS."""
    fake = FakePostgresServer(request.getfixturevalue("certificate") if request.param == "tls" else None)
    yield fake
    fake.stop()


async def _ready(
    server: FakePostgresServer, repository_class: type = PostgreSQLRepository, scheme: str = "postgresql"
) -> Any:  # noqa: ANN401 - a repository
    """A repository of ``server`` past initialize()."""
    server.column = "cnt"
    repository = repository_class(server.url(scheme))
    await repository.initialize()
    server.statements.clear()
    return repository


async def _fails(call: Any) -> tuple[SchemaException, float]:  # noqa: ANN401 - an awaitable
    """The SchemaException of ``call``, and the seconds it took."""
    started = time.monotonic()
    with pytest.raises(SchemaException) as raised:
        await call
    return raised.value, time.monotonic() - started


def _watchers() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == THREAD]


async def _all_closed(server: FakePostgresServer) -> bool:
    """Whether every client of ``server`` has gone, within a second."""
    for _ in range(100):
        if server.opened == server.closed:
            return True
        await asyncio.sleep(0.01)
    return False


# ── Each wait ends ─────────────────────────────────────────────────────

SCHEMA_ERROR = (
    "stopped waiting after 1.125 s, because the server did not finish its answer or stop the statement at the 1 s of "
    "NLP2SQL_SCHEMA_TIMEOUT. The server, or a pooler or proxy in front of it, may have stopped answering; if the "
    "catalog is only slow to read, set NLP2SQL_SCHEMA_TIMEOUT to more seconds, or to 0 for no limit."
)


@BOTH
@pytest.mark.asyncio
async def test_initialize_stops_waiting(any_server: FakePostgresServer, repository_class: type, scheme: str) -> None:
    any_server.silent_on = "SELECT 1"
    repository = repository_class(any_server.url(scheme))

    error, seconds = await _fails(repository.initialize())

    assert str(error) == f"Database initialization failed: {SCHEMA_ERROR}"
    assert 1 < seconds < PROMPT
    assert not repository._initialized
    # The connection is closed at once, not when the error is garbage-collected
    assert await _all_closed(any_server)


@pytest.mark.asyncio
async def test_a_schema_read_stops_waiting(any_server: FakePostgresServer) -> None:
    repository = await _ready(any_server)
    any_server.silent_on = "WITH table_info"

    error, seconds = await _fails(repository.get_tables(force_refresh=True))

    assert str(error) == f"Failed to get tables: {SCHEMA_ERROR}"
    assert 1 < seconds < PROMPT


@pytest.mark.asyncio
async def test_redshifts_first_probe_that_gets_no_answer_ends_initialize(server: FakePostgresServer) -> None:
    # Another error of a probe is skipped: the next view would wait as long, and
    # information_schema leaves tables out with no error
    server.silent_on = "FROM svv_tables"

    error, seconds = await _fails(RedshiftRepository(server.url("redshift")).initialize())

    assert str(error) == f"Database initialization failed: {SCHEMA_ERROR}"
    assert seconds < PROMPT
    assert not [statement for statement in server.statements if "information_schema" in statement]


@pytest.mark.asyncio
async def test_redshifts_tables_are_not_read_from_another_view(server: FakePostgresServer) -> None:
    repository = await _ready(server, RedshiftRepository, "redshift")
    server.silent_on = "LEFT JOIN"

    error, _ = await _fails(repository.get_tables(force_refresh=True))

    assert str(error) == f"Failed to get tables: {SCHEMA_ERROR}"
    assert not [statement for statement in server.statements if "information_schema" in statement]


QUERY_ERROR = (
    "Query execution failed: stopped waiting after 0.25 s, because the server did not finish its answer or stop the "
    "query at the 0.125 s statement timeout. The server, or a pooler or proxy in front of it, may have stopped "
    "answering. The Python API sets the limit with timeout_seconds; the CLI and the MCP server have no option for it."
)
# The statement that gets no answer, the row cap, and the cursor the query runs on
SILENT = {
    "search-path": ("SET search_path", 5),
    "statement-timeout": ("SET statement_timeout", 5),
    "client-cursor": ("SELECT n FROM numbers", 5),
    "every-row": ("SELECT n FROM numbers", None),
    "declare": ("DECLARE", 5),
    "fetch": ("FETCH", 5),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("silent_on", "limit"), SILENT.values(), ids=SILENT)
async def test_a_query_stops_waiting(any_server: FakePostgresServer, silent_on: str, limit: int | None) -> None:
    repository = await _ready(any_server)
    any_server.silent_on = silent_on
    # A LIMIT above the cap runs on a named cursor
    sql = "SELECT n FROM numbers LIMIT 9" if silent_on in ("DECLARE", "FETCH") else "SELECT n FROM numbers"

    error, seconds = await _fails(repository.execute_query(sql, limit=limit, timeout_seconds=LIMIT))

    assert str(error) == QUERY_ERROR
    assert "executed_sql" in error.details
    assert silent_on in any_server.statements[-1]
    assert 0.2 < seconds < PROMPT  # noqa: PLR2004
    assert await _all_closed(any_server)
    assert not _watchers()


@pytest.mark.asyncio
async def test_a_redshift_query_stops_waiting(any_server: FakePostgresServer) -> None:
    repository = await _ready(any_server, RedshiftRepository, "redshift")
    any_server.silent_on = "SELECT n FROM numbers"

    error, seconds = await _fails(repository.execute_query("SELECT n FROM numbers", timeout_seconds=LIMIT))

    assert str(error) == QUERY_ERROR
    assert seconds < PROMPT


# ── A server that answers is waited for ────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repository_class", "scheme", "sql"),
    [
        (PostgreSQLRepository, "postgresql", "SELECT n FROM numbers"),
        (PostgreSQLRepository, "postgresql", "SELECT n FROM numbers LIMIT 9"),
        (RedshiftRepository, "redshift", "SELECT n FROM numbers"),
    ],
    ids=["client", "named", "redshift"],
)
async def test_each_statement_has_the_whole_limit(
    server: FakePostgresServer, repository_class: type, scheme: str, sql: str
) -> None:
    repository = await _ready(server, repository_class, scheme)
    # 1.05 s for each statement, so any two of these with one limit would pass it
    server.delays = dict.fromkeys(("SET search_path", "SET statement_timeout", "SET default_transaction"), 0.7)
    server.delays |= {"SELECT": 0.7, "FETCH": 0.7}

    result = await repository.execute_query(sql, limit=5, timeout_seconds=0.925)

    assert result["results"] == [{"cnt": 1}]


def test_a_schema_read_of_redshift_has_the_whole_limit(server: FakePostgresServer) -> None:
    repository = asyncio.run(_ready(server, RedshiftRepository, "redshift"))
    # 1.125 s for the SET LOCAL and as much for the read
    server.delays = {"SET LOCAL": 0.7, "FROM numbers": 0.7}

    assert repository._execute_query("SELECT cnt FROM numbers") == [{"cnt": 1}]


@BOTH
@pytest.mark.asyncio
async def test_the_servers_own_timeout_comes_first(
    any_server: FakePostgresServer, repository_class: type, scheme: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_timeouts, "CLIENT_TIMEOUT_MARGIN_SECONDS", 2)
    repository = await _ready(any_server, repository_class, scheme)
    any_server.errors = {"FROM numbers": STATEMENT_TIMEOUT}
    any_server.delays = {"FROM numbers": 0.3}

    error, _ = await _fails(repository.execute_query("SELECT n FROM numbers", timeout_seconds=0.3))

    assert str(error).startswith(
        "Query execution failed: cancelled after 0.3 s (statement timeout): canceling statement due to statement "
        "timeout"
    )
    assert DefaultErrorClassifier().classify(str(error), DatabaseType.POSTGRES, "").category == "timeout"


@pytest.mark.asyncio
async def test_an_error_of_the_query_keeps_its_words(any_server: FakePostgresServer) -> None:
    repository = await _ready(any_server)
    any_server.errors = {"FROM numbers": server_error("42P01", 'relation "numbers" does not exist')}

    error, _ = await _fails(repository.execute_query("SELECT n FROM numbers", timeout_seconds=1))

    assert str(error).strip() == 'Query execution failed: relation "numbers" does not exist'


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [None, 100], ids=["every-row", "capped"])
async def test_a_result_that_arrives_slowly(any_server: FakePostgresServer, limit: int | None) -> None:
    repository = await _ready(any_server)
    any_server.rows = 20
    any_server.seconds_per_row = 0.02

    result = await repository.execute_query("SELECT n FROM numbers", limit=limit, timeout_seconds=PROMPT)
    assert [row["cnt"] for row in result["results"]] == list(range(1, 21))

    # The limit counts the whole statement, not only the silence: an error, never a part of the rows
    any_server.seconds_per_row = 0.1
    error, seconds = await _fails(repository.execute_query("SELECT n FROM numbers", limit=limit, timeout_seconds=LIMIT))
    assert "stopped waiting after 0.25 s" in str(error)
    assert seconds < 1.5  # noqa: PLR2004 - the rows take 2 s


@pytest.mark.asyncio
async def test_a_limit_of_0_waits(server: FakePostgresServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "schema_timeout", 0)
    started: list[object] = []
    monkeypatch.setattr(_client_limit, "_Watch", lambda *args: started.append(args))
    # Longer than the margin
    server.delays = {"SELECT": 2 * MARGIN}
    server.column = "cnt"
    repository = PostgreSQLRepository(server.url())

    await repository.initialize()
    rows = await asyncio.to_thread(repository._execute_query, "SELECT 1 AS n")
    result = await repository.execute_query("SELECT n FROM numbers", timeout_seconds=0)

    assert (rows, result["results"]) == ([{"cnt": 1}], [{"cnt": 1}])
    assert started == []


# ── A statement_timeout in the URL or PGOPTIONS ────────────────────────

NOT_SET = (1, "NLP2SQL_SCHEMA_TIMEOUT")
THEIRS = "the statement_timeout in the URL or PGOPTIONS"


@pytest.mark.parametrize(
    ("url_options", "variable", "expected"),
    [
        (None, None, NOT_SET),
        ("-c search_path=sales", None, NOT_SET),
        ("-c statement_timeout=5000", None, (5, THEIRS)),
        ("-c statement_timeout=5s -c search_path=sales", None, (5, THEIRS)),
        ("--statement-timeout=250ms", None, (0.25, THEIRS)),
        ("-cstatement_timeout=2min", None, (120, THEIRS)),
        ("-c statement_timeout=1.5h", None, (5400, THEIRS)),
        (None, "-c statement_timeout=7s", (7, THEIRS)),
        # libpq does not read PGOPTIONS when the URL has options
        ("-c statement_timeout=5s", "-c statement_timeout=7s", (5, THEIRS)),
        ("-c search_path=sales", "-c statement_timeout=7s", (0, THEIRS)),
        # The server keeps the last one
        ("-c statement_timeout=5s -c statement_timeout=9s", None, (9, THEIRS)),
        # No limit, or one that cannot be read here: the client sets none, and never cuts a
        # read the server would have let go on
        ("-c statement_timeout=0", None, (0, THEIRS)),
        ("-c statement_timeout=5\\ s", None, (0, THEIRS)),
        ("-c statement_timeout='5s'", None, (0, THEIRS)),
    ],
)
def test_the_client_waits_past_the_statement_timeout_of_the_user(
    monkeypatch: pytest.MonkeyPatch, url_options: str | None, variable: str | None, expected: tuple[float, str]
) -> None:
    if variable is not None:
        monkeypatch.setenv("PGOPTIONS", variable)

    assert libpq_schema_limit({} if url_options is None else {"options": url_options}) == expected


def test_no_schema_timeout_is_no_limit_on_the_client_either(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "schema_timeout", 0)

    assert libpq_schema_limit({"options": "-c statement_timeout=5s"}).seconds == 0


@pytest.mark.asyncio
async def test_the_error_names_the_statement_timeout_of_the_user(server: FakePostgresServer) -> None:
    server.silent_on = "SELECT 1"
    repository = PostgreSQLRepository(server.url(parameters="?options=-c%20statement_timeout%3D125ms"))

    error, seconds = await _fails(repository.initialize())

    assert str(error) == (
        "Database initialization failed: stopped waiting after 0.25 s, because the server did not finish its answer or "
        "stop the statement at the 0.125 s of the statement_timeout in the URL or PGOPTIONS. The server, or a pooler "
        "or proxy in front of it, may have stopped answering."
    )
    assert seconds < 1


# ── Not a mistake in the SQL ───────────────────────────────────────────


@BOTH
@pytest.mark.asyncio
@pytest.mark.parametrize("initialized", [True, False], ids=["query", "initialize"])
async def test_repair_does_not_call_the_model(
    any_server: FakePostgresServer, repository_class: type, scheme: str, initialized: bool
) -> None:
    repository = await _ready(any_server, repository_class, scheme)
    # An execution port of a user's own may hold a repository that is not initialized
    repository._initialized = initialized
    any_server.silent_on = "SELECT"
    sql = "SELECT n FROM numbers"
    service = _service(sql, sql, sql, sql)
    service.execution_port = SchemaRepositoryExecutionAdapter(repository)

    database_type = DatabaseType.REDSHIFT if repository_class is RedshiftRepository else DatabaseType.POSTGRES
    result = await service.generate_sql(QUESTION, database_type, execution_mode=REPAIR_MODE, timeout_seconds=LIMIT)

    assert service.ai_provider.generate_query.await_count == 1
    execution = result["metadata"]["execution_validation"]
    assert (execution["error_category"], execution["decision"]) == (
        "server_not_answering",
        "non_retryable:server_not_answering",
    )
    assert result["validation"]["is_valid"] is False


PYMYSQL_WORDS = {
    "plain": "Lost connection to MySQL server during query (timed out)",
    "tls": "Lost connection to MySQL server during query (The read operation timed out)",
}
NOT_ANSWERED = {
    "repository-query": client_timeout_error(30, 35),
    "repository-initialize": f"Database initialization failed: {schema_not_answered_error(60, 'the limit', 65)}",
    "repository-mysql": client_timeout_error(30, 35, "(2013, 'function, column, statement timeout')"),
    # From a repository or an execution port that is not nlp2sql's
    **{f"pymysql-{name}": f"(2013, '{words}')" for name, words in PYMYSQL_WORDS.items()},
    **{f"pymysql-{name}-text": words for name, words in PYMYSQL_WORDS.items()},
}


@pytest.mark.parametrize("database_type", list(DatabaseType), ids=lambda database_type: database_type.value)
@pytest.mark.parametrize("message", NOT_ANSWERED.values(), ids=NOT_ANSWERED)
def test_no_answer_is_not_repaired(message: str, database_type: DatabaseType) -> None:
    info = DefaultErrorClassifier().classify(message, database_type, "SELECT n FROM numbers")

    assert (info.category, info.retryable, info.message) == ("server_not_answering", False, message)
    # Not counted as a timeout of the query either
    assert not names_the_limit(message)


@pytest.mark.parametrize(
    ("message", "category"),
    [
        ('Query execution failed: column "stopped waiting after 35 s" does not exist', "missing_column"),
        ('Query execution failed: relation "during query (timed out)" does not exist', "missing_column"),
        ("Query execution failed: server closed the connection unexpectedly", "execution_error"),
    ],
)
def test_other_errors_keep_their_category(message: str, category: str) -> None:
    assert DefaultErrorClassifier().classify(message, DatabaseType.POSTGRES, "").category == category


# ── asyncio ────────────────────────────────────────────────────────────


def test_a_program_that_gave_the_question_up_can_exit(server: FakePostgresServer) -> None:
    async def main() -> None:
        repository = await _ready(server)
        server.silent_on = "FROM numbers"
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(repository.execute_query("SELECT n FROM numbers", timeout_seconds=0.5), 0.1)

    started = time.monotonic()
    # asyncio.run() waits for the thread of the query before it returns
    asyncio.run(main())

    assert time.monotonic() - started < PROMPT


@pytest.mark.asyncio
async def test_the_default_thread_pool_is_free_again(server: FakePostgresServer) -> None:
    repository = await _ready(server)
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(2))
    server.silent_on = "FROM silent"

    given_up = [
        asyncio.wait_for(repository.execute_query("SELECT n FROM silent", timeout_seconds=0.3), 0.05) for _ in range(4)
    ]
    errors = await asyncio.gather(*given_up, return_exceptions=True)
    result = await asyncio.wait_for(repository.execute_query("SELECT n FROM numbers", timeout_seconds=5), PROMPT)

    assert {type(error) for error in errors} == {TimeoutError}
    assert result["results"] == [{"cnt": 1}]


# ── The timer ──────────────────────────────────────────────────────────


def _connection(end: socket.socket) -> SimpleNamespace:
    return SimpleNamespace(fileno=end.fileno)


def _wait_until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + PROMPT
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def test_a_late_timer_leaves_the_next_connection_alone() -> None:
    ours, server_end = socket.socketpair()
    other, other_end = socket.socketpair()
    server_end.settimeout(PROMPT)
    with client_limit(_connection(ours), LIMIT):
        # The connection closes while its timer runs, and another one gets its number
        os.dup2(other.fileno(), ours.fileno())
        # The timer fires: it ends the connection it was made for
        assert server_end.recv(1) == b""
        for sender, receiver in ((ours, other_end), (other_end, ours)):
            sender.sendall(b"alive")
            assert receiver.recv(5) == b"alive"
    for end in (ours, server_end, other, other_end):
        end.close()


def test_a_timer_that_is_not_needed_leaves_the_connection_open(monkeypatch: pytest.MonkeyPatch) -> None:
    ours, server_end = socket.socketpair()
    duplicates = []
    duplicate = socket.fromfd
    monkeypatch.setattr(socket, "fromfd", lambda *args: duplicates.append(duplicate(*args)) or duplicates[-1])

    with client_limit(_connection(ours), LIMIT) as restart:
        restart()
    # stop() waits for the thread, and closes the duplicate instead of leaving it to Python
    assert not _watchers()
    assert [closed.fileno() for closed in duplicates] == [-1]
    time.sleep(2 * LIMIT)

    ours.sendall(b"alive")
    assert server_end.recv(5) == b"alive"
    ours.close()
    server_end.close()


def test_a_limit_longer_than_a_thread_can_wait() -> None:
    # threading.TIMEOUT_MAX is 49 days on Windows, and a limit can be a year
    ours, server_end = socket.socketpair()
    with client_limit(_connection(ours), threading.TIMEOUT_MAX * 2):
        time.sleep(0.05)
        assert len(_watchers()) == 1
    ours.close()
    server_end.close()


def test_a_thread_that_cannot_start_leaves_no_descriptor(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(thread: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    ours, server_end = socket.socketpair()
    before = _descriptors()
    monkeypatch.setattr(threading.Thread, "start", refuse)

    with pytest.raises(RuntimeError, match="can't start new thread"), client_limit(_connection(ours), 1):
        pass

    assert _descriptors() == before
    ours.close()
    server_end.close()


class ErrorOfTheServer(psycopg2.Error):
    pgcode = "57014"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        # What the driver says of the socket that the timer shut down
        (psycopg2.OperationalError("server closed the connection unexpectedly"), ServerNotAnsweringError),
        # An answer that arrived as the limit passed, and an error of nlp2sql's own
        (ErrorOfTheServer("canceling statement due to statement timeout"), ErrorOfTheServer),
        (KeyError("n"), KeyError),
    ],
    ids=["driver", "server", "own"],
)
def test_only_the_drivers_error_becomes_no_answer(error: Exception, expected: type) -> None:
    ours, server_end = socket.socketpair()
    # A timer that never fires fails the test instead of blocking it
    server_end.settimeout(PROMPT)
    with pytest.raises(expected), client_limit(_connection(ours), 0.01):
        # The timer has fired
        assert server_end.recv(1) == b""
        raise error
    ours.close()
    server_end.close()


def test_an_error_before_the_limit_is_kept() -> None:
    ours, server_end = socket.socketpair()
    with pytest.raises(psycopg2.OperationalError, match="closed the connection"), client_limit(_connection(ours), 60):
        raise psycopg2.OperationalError("server closed the connection unexpectedly")
    ours.close()
    server_end.close()


def _descriptors() -> int:
    for folder in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(folder):
            return len(os.listdir(folder))
    pytest.skip("no way to count descriptors here")


def test_many_queries_in_threads_leave_nothing_behind(any_server: FakePostgresServer) -> None:
    repository = asyncio.run(_ready(any_server))
    any_server.silent_on = "FROM silent"

    def ask(number: int) -> str:
        table = "silent" if number % 10 == 0 else "numbers"
        cap = " LIMIT 9" if number % 2 else ""
        sql = f"SELECT n FROM {table}{cap}"  # noqa: S608 - one of the two names above
        try:
            timeout_seconds = LIMIT if table == "silent" else 10
            result = asyncio.run(repository.execute_query(sql, limit=5, timeout_seconds=timeout_seconds))
        except SchemaException as error:
            return "not answered" if "stopped waiting" in str(error) else str(error)
        return "answered" if result["results"] == [{"cnt": 1}] else str(result)

    gc.collect()
    before = _descriptors()
    with ThreadPoolExecutor(16) as pool:
        answers = list(pool.map(ask, range(300)))
    gc.collect()

    assert answers == ["not answered" if number % 10 == 0 else "answered" for number in range(300)]
    assert not _watchers()
    # The server's ends, in this process too, close a moment after the client's
    _wait_until(lambda: any_server.opened == any_server.closed)
    _wait_until(lambda: _descriptors() <= before)
