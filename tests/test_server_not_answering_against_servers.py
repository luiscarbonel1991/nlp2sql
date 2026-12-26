"""A real server behind a relay that stops forwarding after the login (#189).

Measured on 0.2.6 with a 2 s limit: connect(), a schema read and a query were still waiting
for PostgreSQL after 40 s. MySQL and MariaDB stopped after 7 s, but over TLS, which both
servers use by default, repair took the error for a mistake in the SQL and called the model 4
times. RedshiftRepository runs against PostgreSQL here: it was not run on a cluster. The
limits are shorter than in nlp2sql, so that each wait takes 1.5 s, and 2 s on MySQL, whose
session limits are whole seconds.
"""

import asyncio
import time
from collections.abc import Iterator
from urllib.parse import urlsplit

import pytest
from conftest import MockAIProvider, MockEmbeddingProvider
from fakes.silent_servers import Relay

import nlp2sql
from nlp2sql.adapters import _timeouts, mysql_repository
from nlp2sql.adapters.mysql_repository import MySQLRepository
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.adapters.redshift_adapter import RedshiftRepository
from nlp2sql.config.settings import settings
from nlp2sql.exceptions import QueryGenerationException, SchemaException
from nlp2sql.ports.ai_provider import QueryContext, QueryResponse

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_caches")]

LIMIT = 1
MARGIN = 0.5
MYSQL_MARGIN = 1
# A wait that ends at its limit is below this; the relay hangs up after 15 s
PROMPT = 5
STOPPED = "stopped waiting after {} s, because the server did not finish its answer or stop the "
POSTGRES_STOPPED = STOPPED.format(1.5)
MYSQL_STOPPED = STOPPED.format(2)


class CountingProvider(MockAIProvider):
    """Gives the same SQL each time, and counts the questions: each would be a paid call."""

    calls = 0

    async def generate_query(self, context: QueryContext) -> QueryResponse:
        self.calls += 1
        return await super().generate_query(context)


@pytest.fixture(autouse=True)
def short_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "schema_timeout", LIMIT)
    monkeypatch.setattr(settings, "connect_timeout", 10)
    monkeypatch.setattr(_timeouts, "CLIENT_TIMEOUT_MARGIN_SECONDS", MARGIN)
    monkeypatch.setattr(mysql_repository, "CLIENT_TIMEOUT_MARGIN_SECONDS", MYSQL_MARGIN)
    monkeypatch.delenv("PGOPTIONS", raising=False)


def _through(url: str) -> Iterator[tuple[str, Relay]]:
    """``url`` through a relay, and the relay."""
    parts = urlsplit(url)
    relay = Relay(parts.hostname or "localhost", parts.port or 5432)
    yield url.replace(f"@{parts.hostname}:{parts.port}", f"@127.0.0.1:{relay.port}"), relay
    relay.stop()


@pytest.fixture
def postgres(postgres_available: str) -> Iterator[tuple[str, Relay]]:
    yield from _through(postgres_available)


@pytest.fixture
def mysql(mysql_available: str) -> Iterator[tuple[str, Relay]]:
    yield from _through(mysql_available)


async def _connect_is_given_up(url: str, relay: Relay, repository_class: type, monkeypatch: pytest.MonkeyPatch) -> str:
    """The error of a connect() whose server goes silent after its first login."""
    monkeypatch.setattr(repository_class, "_get_connection", relay.silent_after_login(repository_class._get_connection))
    started = time.monotonic()
    with pytest.raises(QueryGenerationException) as raised:
        await nlp2sql.connect(url, provider=MockAIProvider(), embedding_provider=MockEmbeddingProvider())
    assert LIMIT < time.monotonic() - started < PROMPT
    return str(raised.value)


async def _one_model_call(url: str, relay: Relay, stopped: str) -> None:
    """ask(repair=True) on a server that goes silent after connect() asks the model once."""
    provider = CountingProvider("SELECT COUNT(*) AS n FROM orders")
    db = await nlp2sql.connect(url, provider=provider, embedding_provider=MockEmbeddingProvider())
    repository = db._service.schema_repository
    repository._get_connection = relay.silent_after_login(repository._get_connection)

    started = time.monotonic()
    result = await db.ask("How many orders are there?", repair=True, timeout_seconds=LIMIT)

    assert LIMIT < time.monotonic() - started < PROMPT
    assert provider.calls == 1
    execution = result.metadata["execution_validation"]
    assert execution["error_category"] == "server_not_answering"
    assert execution["error"].startswith(f"Query execution failed: {stopped}query at the 1 s statement timeout")


class TestPostgres:
    @pytest.mark.asyncio
    async def test_connect(self, postgres: tuple[str, Relay], monkeypatch: pytest.MonkeyPatch) -> None:
        error = await _connect_is_given_up(*postgres, PostgreSQLRepository, monkeypatch)

        assert (
            f"Database initialization failed: {POSTGRES_STOPPED}statement at the 1 s of NLP2SQL_SCHEMA_TIMEOUT. "
            in error
        )

    @pytest.mark.asyncio
    async def test_repair_makes_no_call(self, postgres: tuple[str, Relay]) -> None:
        await _one_model_call(*postgres, POSTGRES_STOPPED)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("repository_class", [PostgreSQLRepository, RedshiftRepository])
    async def test_each_wait(self, postgres: tuple[str, Relay], repository_class: type) -> None:
        url, relay = postgres
        repository = repository_class(url)
        await repository.initialize()
        repository._get_connection = relay.silent_after_login(repository._get_connection)

        # A schema read, a client cursor and, on PostgreSQL, a named one
        for call, error in (
            (repository.get_tables(force_refresh=True), "Failed to get tables"),
            (repository.execute_query("SELECT id FROM orders", timeout_seconds=LIMIT), "Query execution failed"),
            (
                repository.execute_query("SELECT id FROM orders LIMIT 5000", timeout_seconds=LIMIT),
                "Query execution failed",
            ),
        ):
            started = time.monotonic()
            with pytest.raises(SchemaException) as raised:
                await call
            assert str(raised.value).startswith(f"{error}: {POSTGRES_STOPPED}")
            assert LIMIT < time.monotonic() - started < PROMPT

        # The server answers again: nothing is left of the connections that were given up
        relay.silent.clear()
        del repository._get_connection
        assert (await repository.execute_query("SELECT 1 AS n", timeout_seconds=LIMIT))["results"] == [{"n": 1}]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [None, 20000], ids=["client", "named"])
    async def test_a_large_result_over_a_slow_link(self, postgres: tuple[str, Relay], limit: int | None) -> None:
        url, relay = postgres
        repository = PostgreSQLRepository(url)
        await repository.initialize()
        # About 1.1 MB. A LIMIT of its own above the cap runs on a named cursor
        sql = "SELECT n, repeat('x', 50) AS pad FROM generate_series(1, 20000) AS n LIMIT 90000"

        # More than the 1 s of a short limit, and well within the limit of 10 s
        relay.bytes_per_second = 1_000_000
        result = await repository.execute_query(sql, limit=limit, timeout_seconds=10)
        assert [row["n"] for row in result["results"]] == list(range(1, 20001))

        # Longer than its limit: an error, not a part of the rows
        relay.bytes_per_second = 200_000
        started = time.monotonic()
        with pytest.raises(SchemaException, match=r"stopped waiting|cancelled after") as raised:
            await repository.execute_query(sql, limit=limit, timeout_seconds=LIMIT)
        assert time.monotonic() - started < PROMPT
        assert raised.value.details["executed_sql"] == sql

    @pytest.mark.asyncio
    async def test_a_question_given_up_by_the_caller_ends(self, postgres: tuple[str, Relay]) -> None:
        url, relay = postgres
        repository = PostgreSQLRepository(url)
        await repository.initialize()
        connect = repository._get_connection
        repository._get_connection = relay.silent_after_login(connect)

        started = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(repository.execute_query("SELECT 1 AS n", timeout_seconds=LIMIT), 0.2)
        # What asyncio.run() waits for before a program can exit
        await asyncio.get_running_loop().shutdown_default_executor()

        assert time.monotonic() - started < PROMPT


class TestMySQL:
    @pytest.mark.asyncio
    async def test_connect(self, mysql: tuple[str, Relay], monkeypatch: pytest.MonkeyPatch) -> None:
        error = await _connect_is_given_up(*mysql, MySQLRepository, monkeypatch)

        assert "Database initialization failed: (2013, 'Lost connection to MySQL server during query (" in error

    @pytest.mark.asyncio
    @pytest.mark.parametrize("parameters", ["", "?ssl_disabled=1"], ids=["tls", "plain"])
    async def test_repair_makes_no_call(self, mysql: tuple[str, Relay], parameters: str) -> None:
        url, relay = mysql

        await _one_model_call(f"{url}{parameters}", relay, MYSQL_STOPPED)

    @pytest.mark.asyncio
    async def test_a_schema_read(self, mysql: tuple[str, Relay]) -> None:
        url, relay = mysql
        repository = MySQLRepository(url)
        await repository.initialize()
        repository._get_connection = relay.silent_after_login(repository._get_connection)

        with pytest.raises(SchemaException) as raised:
            await repository.get_tables(force_refresh=True)

        # Over TLS too, which 0.2.6 did not recognize
        assert str(raised.value).startswith(
            f"Failed to get tables: {MYSQL_STOPPED}statement at the 1 s of NLP2SQL_SCHEMA_TIMEOUT: (2013, "
        )
