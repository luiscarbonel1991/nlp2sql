"""A query that times out is not run again, a question's timeouts are repaired once, and the error names the limit.

Issue #161: with repair on, a stand-in provider that answered the same slow self-join to
every request made nlp2sql run it four times, 30 s each, and the error, "canceling statement
due to statement timeout", named neither the limit nor how to change it. No database and no
LLM here: tests/test_repair_after_timeout_against_postgres.py and
tests/test_repair_after_timeout_against_mysql.py run real timeouts.
"""

import socket
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from test_mysql_repository import URL as MYSQL_URL
from test_mysql_repository import FakeCursor, FakeDriver

from nlp2sql.adapters import mysql_repository
from nlp2sql.adapters.default_error_classifier import DefaultErrorClassifier
from nlp2sql.adapters.default_repair_policy import DefaultRepairPolicy
from nlp2sql.adapters.mysql_repository import MySQLRepository
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.adapters.redshift_adapter import RedshiftRepository
from nlp2sql.core.entities import DatabaseType, ExecutionErrorInfo
from nlp2sql.core.sql_safety import statement_key
from nlp2sql.core.statement_timeout import TIMEOUTS_REPAIRED, client_timeout_error, statement_timeout_error
from nlp2sql.exceptions import SchemaException
from nlp2sql.ports.ai_provider import QueryResponse
from nlp2sql.services.query_service import QueryGenerationService

SCHEMA_CONTEXT = "Table: orders\nColumns:\n  - id integer NOT NULL\n  - customer_id integer NULL"
QUESTION = "Which customers placed the same order twice?"
SLOW_SQL = "SELECT a.customer_id FROM orders a JOIN orders b ON a.customer_id = b.customer_id"
OTHER_SLOW_SQL = "SELECT customer_id FROM orders GROUP BY customer_id HAVING COUNT(*) > 1"
CHEAP_SQL = "SELECT customer_id FROM orders LIMIT 10"

PG_TIMEOUT = statement_timeout_error(30, "canceling statement due to statement timeout\n")
MISSING_COLUMN = 'Query execution failed: column "customer" does not exist'
# PostgreSQL adds a CONTEXT line when the limit stops the query inside a function, as
# PostgreSQL 16 does for a cross join of information_schema.columns, whose columns call SQL
# functions, and for a PL/pgSQL function, whose line quotes the statement it ran
PG_TIMEOUTS_WITH_CONTEXT = {
    "sql-function": (
        'canceling statement due to statement timeout\nCONTEXT:  SQL function "_pg_truetypmod" statement 1\n'
    ),
    "plpgsql-function": (
        "canceling statement due to statement timeout\n"
        'CONTEXT:  SQL statement "SELECT COUNT(*) FROM orders o JOIN customers c ON c.id = o.customer_id"\n'
        "PL/pgSQL function order_count(integer) line 3 at SQL statement\n"
    ),
}

REPAIR_MODE = "generate_validate_repair"


def _service(*answers: str, max_attempts: int = 3) -> QueryGenerationService:
    """A service that executes and repairs: the model gives ``answers`` in turn."""
    ai_provider = MagicMock()
    ai_provider.default_max_tokens = None
    ai_provider.default_temperature = None
    ai_provider.generate_query = AsyncMock(
        side_effect=[
            QueryResponse(sql=sql, explanation="", confidence=0.9, tokens_used=10, provider="fake") for sql in answers
        ]
    )
    service = QueryGenerationService(ai_provider=ai_provider, schema_repository=MagicMock())
    service.schema_manager = MagicMock()
    service.schema_manager.find_relevant_tables = AsyncMock(return_value=[("orders", 0.9)])
    service.schema_manager.get_optimal_schema_context = AsyncMock(return_value=SCHEMA_CONTEXT)
    service._validate_column_names = AsyncMock(return_value=[])
    service.error_classifier = DefaultErrorClassifier()
    service.repair_policy = DefaultRepairPolicy(max_attempts=max_attempts)
    service.execution_port = MagicMock()
    return service


def _executed(service: QueryGenerationService) -> list[str]:
    return [call.args[0] for call in service.execution_port.execute_readonly.await_args_list]


# ── The repair loop ──────────────────────────────────────────────────


class TestTheSqlThatTimedOutIsNotRunAgain:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "repaired",
        [
            SLOW_SQL,
            f"{SLOW_SQL};",
            "-- Joined on the customer\n" + SLOW_SQL.replace(" JOIN ", "\n  JOIN "),
            f"/* same query */ {SLOW_SQL}  ",
            SLOW_SQL.lower(),
            SLOW_SQL.upper(),
        ],
        ids=[
            "identical",
            "trailing-semicolon",
            "line-comment-and-new-lines",
            "block-comment-and-spaces",
            "keywords-in-lower-case",
            "keywords-and-names-in-upper-case",
        ],
    )
    async def test_the_same_sql_back_from_the_repair_is_not_executed(self, repaired: str) -> None:
        service = _service(SLOW_SQL, repaired, repaired, repaired)
        service.execution_port.execute_readonly = AsyncMock(side_effect=SchemaException(PG_TIMEOUT))

        result = await service.generate_sql(QUESTION, DatabaseType.POSTGRES, execution_mode=REPAIR_MODE)

        # Before: run four times, 30 s each, with three repairs
        assert _executed(service) == [SLOW_SQL]
        assert service.ai_provider.generate_query.await_count == 2  # noqa: PLR2004 - the question and one repair
        execution = result["metadata"]["execution_validation"]
        assert execution["success"] is False
        assert execution["error_category"] == "timeout"
        assert execution["decision"] == "same_sql_as_timeout"
        assert execution["error"] == f"{PG_TIMEOUT} The repaired SQL is the same, so it was not run again."
        assert result["sql"] == repaired
        assert result["validation"]["is_valid"] is False
        assert f"Execution failed: {execution['error']}" in result["validation"]["errors"]
        assert [attempt["error_category"] for attempt in result["metadata"]["repair_attempts"]] == ["timeout"]

    @pytest.mark.asyncio
    async def test_a_query_that_timed_out_is_not_run_again_after_another_error(self) -> None:
        # The timeout's repair fails fast on a column, and that repair brings the slow query back
        service = _service(SLOW_SQL, "SELECT customer FROM orders", SLOW_SQL)
        service.execution_port.execute_readonly = AsyncMock(
            side_effect=[SchemaException(PG_TIMEOUT), SchemaException(MISSING_COLUMN)]
        )

        result = await service.generate_sql(QUESTION, DatabaseType.POSTGRES, execution_mode=REPAIR_MODE)

        assert _executed(service) == [SLOW_SQL, "SELECT customer FROM orders"]
        assert result["metadata"]["execution_validation"]["decision"] == "same_sql_as_timeout"
        assert [attempt["error_category"] for attempt in result["metadata"]["repair_attempts"]] == [
            "timeout",
            "missing_column",
        ]

    @pytest.mark.asyncio
    async def test_a_timeout_inside_a_function_is_not_run_again(self) -> None:
        # Its CONTEXT line holds "function", and the PL/pgSQL one quotes a statement: before,
        # the timeout was function_not_supported, so the same SQL ran four times
        timeout = statement_timeout_error(30, PG_TIMEOUTS_WITH_CONTEXT["sql-function"])
        service = _service(SLOW_SQL, SLOW_SQL, SLOW_SQL, SLOW_SQL)
        service.execution_port.execute_readonly = AsyncMock(side_effect=SchemaException(timeout))

        result = await service.generate_sql(QUESTION, DatabaseType.POSTGRES, execution_mode=REPAIR_MODE)

        assert _executed(service) == [SLOW_SQL]
        execution = result["metadata"]["execution_validation"]
        assert (execution["error_category"], execution["decision"]) == ("timeout", "same_sql_as_timeout")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("slow", "repaired"),
        [
            (f"{SLOW_SQL} WHERE a.status = 'Open'", f"{SLOW_SQL} WHERE a.status = 'open'"),
            ('SELECT "Customer_Id" FROM orders', 'SELECT "customer_id" FROM orders'),
        ],
        ids=["string-literal", "quoted-name"],
    )
    async def test_a_literal_or_a_quoted_name_in_another_case_is_another_query(self, slow: str, repaired: str) -> None:
        service = _service(slow, repaired)
        service.execution_port.execute_readonly = AsyncMock(
            side_effect=[SchemaException(PG_TIMEOUT), {"row_count": 1, "execution_time_ms": 1.0}]
        )

        result = await service.generate_sql(QUESTION, DatabaseType.POSTGRES, execution_mode=REPAIR_MODE)

        assert _executed(service) == [slow, repaired]
        assert result["validation"]["is_valid"] is True


class TestOneRepairAfterATimeout:
    @pytest.mark.asyncio
    async def test_a_different_query_gets_exactly_one_repair(self) -> None:
        service = _service(SLOW_SQL, OTHER_SLOW_SQL, CHEAP_SQL, CHEAP_SQL)
        service.execution_port.execute_readonly = AsyncMock(side_effect=SchemaException(PG_TIMEOUT))

        result = await service.generate_sql(QUESTION, DatabaseType.POSTGRES, execution_mode=REPAIR_MODE)

        # Before: four queries run and three repairs, with retry_attempts = 3
        assert _executed(service) == [SLOW_SQL, OTHER_SLOW_SQL]
        assert service.ai_provider.generate_query.await_count == 2  # noqa: PLR2004
        execution = result["metadata"]["execution_validation"]
        assert execution["decision"] == "timeout_repair_limit_reached"
        assert execution["error"] == PG_TIMEOUT
        assert result["sql"] == OTHER_SLOW_SQL
        assert [attempt["error_category"] for attempt in result["metadata"]["repair_attempts"]] == ["timeout"]

    @pytest.mark.asyncio
    async def test_the_repair_of_a_timeout_can_still_succeed(self) -> None:
        service = _service(SLOW_SQL, CHEAP_SQL)
        service.execution_port.execute_readonly = AsyncMock(
            side_effect=[SchemaException(PG_TIMEOUT), {"row_count": 10, "execution_time_ms": 1.0}]
        )

        result = await service.generate_sql(QUESTION, DatabaseType.POSTGRES, execution_mode=REPAIR_MODE)

        assert _executed(service) == [SLOW_SQL, CHEAP_SQL]
        assert result["validation"]["is_valid"] is True
        assert result["sql"] == CHEAP_SQL

    @pytest.mark.asyncio
    async def test_other_errors_keep_their_attempts(self) -> None:
        answers = [
            "SELECT customer FROM orders",
            "SELECT customer_name FROM orders",
            "SELECT customers FROM orders",
            "SELECT client_id FROM orders",
        ]
        service = _service(*answers)
        service.execution_port.execute_readonly = AsyncMock(side_effect=SchemaException(MISSING_COLUMN))

        result = await service.generate_sql(QUESTION, DatabaseType.POSTGRES, execution_mode=REPAIR_MODE)

        assert _executed(service) == answers
        assert result["metadata"]["execution_validation"]["decision"] == "repair_attempt_limit_reached"
        assert [attempt["error_category"] for attempt in result["metadata"]["repair_attempts"]] == [
            "missing_column"
        ] * 3

    @pytest.mark.asyncio
    async def test_errors_after_the_repaired_timeout_keep_their_attempts(self) -> None:
        answers = [SLOW_SQL, "SELECT customer FROM orders", "SELECT customer_name FROM orders", CHEAP_SQL]
        service = _service(*answers)
        service.execution_port.execute_readonly = AsyncMock(
            side_effect=[
                SchemaException(PG_TIMEOUT),
                SchemaException(MISSING_COLUMN),
                SchemaException(MISSING_COLUMN),
                {"row_count": 10, "execution_time_ms": 1.0},
            ]
        )

        result = await service.generate_sql(QUESTION, DatabaseType.POSTGRES, execution_mode=REPAIR_MODE)

        assert _executed(service) == answers
        assert result["validation"]["is_valid"] is True
        assert [attempt["error_category"] for attempt in result["metadata"]["repair_attempts"]] == [
            "timeout",
            "missing_column",
            "missing_column",
        ]

    @pytest.mark.asyncio
    async def test_a_timeout_after_other_errors_still_gets_its_repair(self) -> None:
        answers = ["SELECT customer FROM orders", SLOW_SQL, CHEAP_SQL]
        service = _service(*answers)
        service.execution_port.execute_readonly = AsyncMock(
            side_effect=[
                SchemaException(MISSING_COLUMN),
                SchemaException(PG_TIMEOUT),
                {"row_count": 10, "execution_time_ms": 1.0},
            ]
        )

        result = await service.generate_sql(QUESTION, DatabaseType.POSTGRES, execution_mode=REPAIR_MODE)

        assert _executed(service) == answers
        assert result["validation"]["is_valid"] is True

    @pytest.mark.asyncio
    async def test_the_attempt_limit_still_comes_first(self) -> None:
        service = _service(SLOW_SQL, CHEAP_SQL, max_attempts=0)
        service.execution_port.execute_readonly = AsyncMock(side_effect=SchemaException(PG_TIMEOUT))

        result = await service.generate_sql(QUESTION, DatabaseType.POSTGRES, execution_mode=REPAIR_MODE)

        assert _executed(service) == [SLOW_SQL]
        assert result["metadata"]["execution_validation"]["decision"] == "repair_attempt_limit_reached"


class TestRepairPolicy:
    def _timeout(self, timeouts_repaired: int) -> ExecutionErrorInfo:
        return ExecutionErrorInfo(
            category="timeout", message=PG_TIMEOUT, retryable=True, metadata={TIMEOUTS_REPAIRED: timeouts_repaired}
        )

    def test_the_first_timeout_is_repaired(self) -> None:
        decision = DefaultRepairPolicy(max_attempts=3).decide(self._timeout(0), DatabaseType.POSTGRES, attempt=0)

        assert (decision.should_retry, decision.reason) == (True, "retryable:timeout")

    def test_a_second_timeout_is_not(self) -> None:
        decision = DefaultRepairPolicy(max_attempts=3).decide(self._timeout(1), DatabaseType.POSTGRES, attempt=1)

        assert (decision.should_retry, decision.reason) == (False, "timeout_repair_limit_reached")

    def test_a_timeout_without_the_count_is_repaired_as_before(self) -> None:
        error = ExecutionErrorInfo(category="timeout", message=PG_TIMEOUT, retryable=True)

        assert DefaultRepairPolicy(max_attempts=3).decide(error, DatabaseType.POSTGRES, attempt=2).should_retry

    def test_other_errors_do_not_count_the_timeouts(self) -> None:
        error = ExecutionErrorInfo(
            category="missing_column", message=MISSING_COLUMN, retryable=True, metadata={TIMEOUTS_REPAIRED: 1}
        )

        assert DefaultRepairPolicy(max_attempts=3).decide(error, DatabaseType.POSTGRES, attempt=1).should_retry


# ── Which queries are the same ───────────────────────────────────────


class TestStatementKey:
    @pytest.mark.parametrize(
        "same",
        [
            "SELECT id FROM orders",
            "SELECT id FROM orders;",
            "SELECT id FROM orders ; ;",
            "  SELECT\n\tid\nFROM orders  ",
            "-- the ids\nSELECT id /* all of them */ FROM orders -- done",
        ],
    )
    def test_comments_whitespace_and_trailing_semicolons_do_not_count(self, same: str) -> None:
        assert statement_key(same) == statement_key("SELECT id FROM orders")

    @pytest.mark.parametrize("same", ["select id from orders", "SELECT ID FROM ORDERS", "Select Id From Orders"])
    def test_the_case_of_keywords_and_unquoted_names_does_not_count(self, same: str) -> None:
        # Before, select after SELECT was another query, and ran again after a timeout
        assert statement_key(same) == statement_key("SELECT id FROM orders")

    @pytest.mark.parametrize(
        "other",
        [
            "SELECT id FROM orders LIMIT 10",
            'SELECT "id" FROM orders',
            "SELECT id FROM orders WHERE note = 'a  b'",
        ],
    )
    def test_any_other_token_counts(self, other: str) -> None:
        assert statement_key(other) != statement_key("SELECT id FROM orders")

    def test_literals_keep_their_content(self) -> None:
        assert statement_key("SELECT 'a  b'") != statement_key("SELECT 'a b'")

    @pytest.mark.parametrize(
        ("written", "other"),
        [
            ("SELECT id FROM orders WHERE status = 'Open'", "SELECT id FROM orders WHERE status = 'open'"),
            ("SELECT $$Open$$", "SELECT $$open$$"),
            ('SELECT "Id" FROM orders', 'SELECT "id" FROM orders'),
            ("SELECT 1E5", "SELECT 1e5"),
            # MySQL reads 0XFF as a column name and 0xff as a number
            ("SELECT 0XFF", "SELECT 0xff"),
            # PostgreSQL folds only A to Z: in a UTF-8 database these are two columns
            ("SELECT Ñame FROM orders", "SELECT ñame FROM orders"),
        ],
        ids=["string-literal", "dollar-quoted-literal", "quoted-name", "number", "hex-number", "non-ascii-letter"],
    )
    def test_literals_quoted_names_and_numbers_keep_their_case(self, written: str, other: str) -> None:
        assert statement_key(written) != statement_key(other)

    def test_a_hash_comment_is_a_comment_under_mysql_rules(self) -> None:
        assert statement_key("SELECT id FROM orders # ids", dialect=DatabaseType.MYSQL) == statement_key(
            "SELECT id FROM orders", dialect=DatabaseType.MYSQL
        )

    def test_under_mysql_rules_names_in_backticks_and_double_quotes_keep_their_case(self) -> None:
        mysql = DatabaseType.MYSQL
        assert statement_key("select id from orders", dialect=mysql) == statement_key(
            "SELECT id FROM orders", dialect=mysql
        )
        assert statement_key("SELECT `Id` FROM orders", dialect=mysql) != statement_key(
            "SELECT `id` FROM orders", dialect=mysql
        )
        assert statement_key('SELECT "Open"', dialect=mysql) != statement_key('SELECT "open"', dialect=mysql)

    def test_unreadable_text_is_compared_by_its_words(self) -> None:
        assert statement_key("SELECT 'open") == statement_key("SELECT   'open")
        assert statement_key("SELECT 'open") != statement_key("SELECT 'other")
        # Where its literals are cannot be told, so the case counts
        assert statement_key("SELECT 'open") != statement_key("select 'open")


# ── The error names the limit ────────────────────────────────────────


class TestTheErrorNamesTheLimit:
    def test_the_message_says_the_limit_and_how_to_change_it(self) -> None:
        message = statement_timeout_error(30, "canceling statement due to statement timeout\n")

        assert message == (
            "Query execution failed: cancelled after 30 s (statement timeout): canceling statement due to statement "
            "timeout. The Python API sets the limit with timeout_seconds; the CLI and the MCP server have no option "
            "for it."
        )

    def test_it_promises_no_option_of_the_cli_or_the_mcp_server(self) -> None:
        for message in (statement_timeout_error(30, "x"), client_timeout_error(30, 35, "x")):
            assert "--" not in message
            assert "timeout_seconds" in message
            assert "the CLI and the MCP server have no option for it" in message


class FakeQueryCanceledError(Exception):
    """psycopg2's QueryCanceled: its SQLSTATE and primary message, as psycopg2 fills them."""

    pgcode = "57014"

    def __init__(self, message: str) -> None:
        super().__init__(f"{message}\n")
        self.diag = SimpleNamespace(message_primary=message)


# A cancel whose words do not say "statement timeout": Redshift's, in the example of AWS's
# documentation of statement_timeout, which another user's CANCEL also gives, and PostgreSQL
# 16's own text for a statement timeout and for a cancel request when lc_messages is Spanish
CANCELS_IN_OTHER_WORDS = {
    "redshift": "Query (150) canceled on user's request",
    "redshift-cancelled": "Query (168) cancelled on user's request",
    "postgres-es-timeout": "cancelando la sentencia debido a que se agotó el tiempo de espera de sentencias",
    "postgres-es-cancel": "cancelando la sentencia debido a una petición del usuario",
}


class FakePostgresConnection:
    """Accepts the session settings, then raises ``error`` for the query, after ``seconds``."""

    def __init__(self, error: Exception, seconds: float = 0.0) -> None:
        self.error = error
        self.seconds = seconds
        # Connected to nothing, for the client's limit to watch
        self._socket = socket.socket()

    def fileno(self) -> int:
        return self._socket.fileno()

    def cursor(self, cursor_factory: object = None) -> "FakePostgresConnection":
        return self

    def execute(self, statement: object) -> None:
        if isinstance(statement, str) and statement.startswith("SELECT"):
            time.sleep(self.seconds)
            raise self.error

    def close(self) -> None:
        self._socket.close()


@pytest.mark.parametrize(
    ("repository_class", "url"),
    [
        (PostgreSQLRepository, "postgresql://reader:secret@db.example.com/shop"),
        (RedshiftRepository, "redshift://reader:secret@cluster.example.com:5439/dwh"),
    ],
    ids=["postgres", "redshift"],
)
class TestPostgresAndRedshiftTimeouts:
    @pytest.mark.asyncio
    async def test_the_statement_timeout_names_the_limit(self, repository_class: type, url: str) -> None:
        repository = repository_class(url)
        repository._initialized = True
        connection = FakePostgresConnection(FakeQueryCanceledError("canceling statement due to statement timeout"))

        with (
            patch.object(repository, "_get_connection", return_value=connection),
            pytest.raises(SchemaException) as error,
        ):
            await repository.execute_query("SELECT COUNT(*) FROM orders", timeout_seconds=7)

        assert str(error.value) == statement_timeout_error(7, "canceling statement due to statement timeout")
        assert DefaultErrorClassifier().classify(str(error.value), DatabaseType.POSTGRES, "").category == "timeout"

    @pytest.mark.asyncio
    async def test_a_cancel_request_is_not_called_a_timeout(self, repository_class: type, url: str) -> None:
        repository = repository_class(url)
        repository._initialized = True
        connection = FakePostgresConnection(FakeQueryCanceledError("canceling statement due to user request"))

        with (
            patch.object(repository, "_get_connection", return_value=connection),
            pytest.raises(SchemaException, match=r"^Query execution failed: canceling statement due to user request"),
        ):
            await repository.execute_query("SELECT COUNT(*) FROM orders", timeout_seconds=7)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("words", CANCELS_IN_OTHER_WORDS.values(), ids=CANCELS_IN_OTHER_WORDS.keys())
    async def test_a_cancel_at_the_limit_in_other_words_names_the_limit(
        self, repository_class: type, url: str, words: str
    ) -> None:
        # Before, only "statement timeout" in the server's words named the limit: Redshift's
        # timeouts were a generic execution_error, repaired three times with the same SQL
        repository = repository_class(url)
        repository._initialized = True
        connection = FakePostgresConnection(FakeQueryCanceledError(words), seconds=0.1)

        with (
            patch.object(repository, "_get_connection", return_value=connection),
            pytest.raises(SchemaException) as error,
        ):
            await repository.execute_query("SELECT COUNT(*) FROM orders", timeout_seconds=0.05)

        assert str(error.value) == statement_timeout_error(0.05, words)
        assert DefaultErrorClassifier().classify(str(error.value), DatabaseType.REDSHIFT, "").category == "timeout"

    @pytest.mark.asyncio
    async def test_redshifts_words_name_the_limit_with_any_sqlstate(self, repository_class: type, url: str) -> None:
        # Which SQLSTATE Redshift gives its cancel is not documented
        error = FakeQueryCanceledError("Query (150) canceled on user's request")
        error.pgcode = "XX000"
        repository = repository_class(url)
        repository._initialized = True
        connection = FakePostgresConnection(error, seconds=0.1)

        with (
            patch.object(repository, "_get_connection", return_value=connection),
            pytest.raises(SchemaException) as raised,
        ):
            await repository.execute_query("SELECT COUNT(*) FROM orders", timeout_seconds=0.05)

        assert str(raised.value) == statement_timeout_error(0.05, "Query (150) canceled on user's request")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("words", CANCELS_IN_OTHER_WORDS.values(), ids=CANCELS_IN_OTHER_WORDS.keys())
    async def test_a_cancel_before_the_limit_in_other_words_is_not_a_timeout(
        self, repository_class: type, url: str, words: str
    ) -> None:
        repository = repository_class(url)
        repository._initialized = True
        connection = FakePostgresConnection(FakeQueryCanceledError(words))

        with (
            patch.object(repository, "_get_connection", return_value=connection),
            pytest.raises(SchemaException) as error,
        ):
            await repository.execute_query("SELECT COUNT(*) FROM orders", timeout_seconds=7)

        assert str(error.value) == f"Query execution failed: {words}\n"


class FakeMySQLError(Exception):
    """A PyMySQL error: the error number, then the message."""


@pytest.fixture
def failing_driver(monkeypatch: pytest.MonkeyPatch) -> FakeDriver:
    """A MySQL driver whose queries fail with ``driver.error``; the server's settings pass."""
    fake = FakeDriver()
    fake.error = None
    record = FakeCursor.execute

    def execute(cursor: FakeCursor, query: str, args: object = None) -> None:
        record(cursor, query, args)
        if query.startswith("SELECT COUNT(*)") and fake.error is not None:
            raise fake.error

    monkeypatch.setattr(mysql_repository, "_load_driver", lambda: fake)
    monkeypatch.setattr(FakeCursor, "execute", execute, raising=True)
    return fake


MYSQL_TIMEOUTS = {
    "mysql": (
        "8.4.13",
        FakeMySQLError(3024, "Query execution was interrupted, maximum statement execution time exceeded"),
    ),
    "mariadb": (
        "11.4.13-MariaDB-ubu2404",
        FakeMySQLError(1969, "Query execution was interrupted (max_statement_time exceeded)"),
    ),
}


class TestMySQLTimeouts:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("version", "error"), MYSQL_TIMEOUTS.values(), ids=MYSQL_TIMEOUTS.keys())
    async def test_the_statement_timeout_names_the_limit(
        self, failing_driver: FakeDriver, version: str, error: Exception
    ) -> None:
        failing_driver.version = version
        failing_driver.error = error

        with pytest.raises(SchemaException) as raised:
            await MySQLRepository(MYSQL_URL).execute_query("SELECT COUNT(*) FROM orders", timeout_seconds=7)

        assert str(raised.value) == statement_timeout_error(7, str(error))
        assert str(raised.value).startswith("Query execution failed: cancelled after 7 s (statement timeout): (")
        assert DefaultErrorClassifier().classify(str(raised.value), DatabaseType.MYSQL, "").category == "timeout"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("words", ["timed out", "The read operation timed out"], ids=["plain", "tls"])
    async def test_the_clients_own_timeout_names_both_waits(self, failing_driver: FakeDriver, words: str) -> None:
        failing_driver.error = FakeMySQLError(2013, f"Lost connection to MySQL server during query ({words})")

        with pytest.raises(SchemaException) as raised:
            await MySQLRepository(MYSQL_URL).execute_query("SELECT COUNT(*) FROM orders", timeout_seconds=7)

        assert str(raised.value).startswith(
            "Query execution failed: stopped waiting after 12 s, because the server did not finish its answer or stop "
            "the query at the 7 s statement timeout: (2013, "
        )
        # Not a timeout of the SQL, which would be repaired (#189)
        info = DefaultErrorClassifier().classify(str(raised.value), DatabaseType.MYSQL, "")
        assert (info.category, info.retryable) == ("server_not_answering", False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("words", ["", " ([Errno 110] Connection timed out)"], ids=["closed", "by-the-system"])
    async def test_a_lost_connection_is_not_called_a_timeout(self, failing_driver: FakeDriver, words: str) -> None:
        failing_driver.error = FakeMySQLError(2013, f"Lost connection to MySQL server during query{words}")

        with pytest.raises(SchemaException) as raised:
            await MySQLRepository(MYSQL_URL).execute_query("SELECT COUNT(*) FROM orders", timeout_seconds=7)

        assert str(raised.value) == (
            f"Query execution failed: (2013, 'Lost connection to MySQL server during query{words}')"
        )


# ── Timeouts are classified as timeouts ──────────────────────────────


TIMEOUT_TEXTS = {
    "postgres": "Query execution failed: canceling statement due to statement timeout",
    "mysql": "Query execution was interrupted, maximum statement execution time exceeded",
    "mariadb": "Query execution was interrupted (max_statement_time exceeded)",
    "repository-postgres": PG_TIMEOUT,
    "repository-mysql": statement_timeout_error(
        30, "(3024, 'Query execution was interrupted, maximum statement execution time exceeded')"
    ),
    "repository-mariadb": statement_timeout_error(
        30, "(1969, 'Query execution was interrupted (max_statement_time exceeded)')"
    ),
}


@pytest.mark.parametrize("database_type", list(DatabaseType), ids=lambda database_type: database_type.value)
@pytest.mark.parametrize("message", TIMEOUT_TEXTS.values(), ids=TIMEOUT_TEXTS.keys())
def test_timeout_texts_are_timeouts_with_or_without_an_error_number(message: str, database_type: DatabaseType) -> None:
    # Before, MySQL's and MariaDB's texts were timeouts only with their error number and on MySQL
    info = DefaultErrorClassifier().classify(message, database_type, SLOW_SQL)

    assert (info.category, info.retryable) == ("timeout", True)
    assert info.message == message


@pytest.mark.parametrize(
    ("message", "database_type"),
    [(TIMEOUT_TEXTS["postgres"], DatabaseType.POSTGRES), (TIMEOUT_TEXTS["repository-mysql"], DatabaseType.MYSQL)],
    ids=["by-text", "by-mysql-error-number"],
)
def test_the_repair_is_told_that_the_same_sql_will_not_run(message: str, database_type: DatabaseType) -> None:
    hints = DefaultErrorClassifier().classify(message, database_type, SLOW_SQL).hints

    assert hints == [
        "Prefer simpler aggregations, fewer joins, and explicit limits.",
        "Write a query that reads less: the same SQL will not be run again.",
    ]


@pytest.mark.parametrize(
    ("message", "category"),
    [
        ('Query execution failed: column "timeout" does not exist', "missing_column"),
        ('Query execution failed: relation "statement_timeouts" does not exist', "missing_column"),
        ("(1054, \"Unknown column 'max_statement_time exceeded' in 'field list'\")", "missing_column"),
    ],
)
def test_an_error_that_quotes_the_words_keeps_its_class(message: str, category: str) -> None:
    assert DefaultErrorClassifier().classify(message, DatabaseType.POSTGRES, "").category == category


@pytest.mark.parametrize("database_type", [DatabaseType.POSTGRES, DatabaseType.REDSHIFT], ids=["postgres", "redshift"])
@pytest.mark.parametrize("server_words", PG_TIMEOUTS_WITH_CONTEXT.values(), ids=PG_TIMEOUTS_WITH_CONTEXT.keys())
def test_a_repositorys_timeout_is_a_timeout_whatever_the_server_adds(
    server_words: str, database_type: DatabaseType
) -> None:
    # The repository names the limit only for a query the limit stopped: its words come first.
    # Before, "function", "relation", "column" or "table" in the CONTEXT line won
    message = statement_timeout_error(30, server_words)

    info = DefaultErrorClassifier().classify(message, database_type, SLOW_SQL)

    assert (info.category, info.retryable) == ("timeout", True)
    assert info.hints == [
        "Prefer simpler aggregations, fewer joins, and explicit limits.",
        "Write a query that reads less: the same SQL will not be run again.",
    ]


@pytest.mark.parametrize(
    "message",
    [
        'Query execution failed: column "cancelled after 30 s (statement timeout)" does not exist',
        "Query execution failed: function cancelled_after(integer) does not exist",
    ],
)
def test_only_the_repositorys_own_words_come_first(message: str) -> None:
    assert DefaultErrorClassifier().classify(message, DatabaseType.POSTGRES, "").category == "missing_column"
