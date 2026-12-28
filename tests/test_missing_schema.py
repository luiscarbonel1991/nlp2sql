"""A schema that does not exist, or that leaves no table to ask about, is an error (#131).

Measured on 0.2.3 with PostgreSQL: `--schema nope` built a prompt with no tables, called
the provider and exited 0, `inspect` printed "Total tables: 0", and connect() returned a
client whose ask() called the provider.

The schema is checked where its tables are read, not when the repository connects:
PostgreSQLRepository.initialize() tests the connection only, as in 0.2.3, so a database
without the default schema "public" still works with `nlp2sql validate`,
create_repository() and the MCP tool run_sql. get_tables() raises SchemaNotFoundException
for a schema that has no tables because it does not exist; connect(),
create_and_initialize_service() and the CLI read the tables with it, after resolving the
provider and before any provider call.

These tests use fakes for the database and the provider:
tests/test_missing_schema_against_postgres.py and tests/test_missing_schema_against_mysql.py
run the same cases against the servers.
"""

import json
import pickle
import socket
import sys
from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import psycopg2
import pytest
from click.testing import CliRunner
from conftest import MockAIProvider, MockEmbeddingProvider
from fakes.fake_openai import FakeOpenAI
from fakes.fake_postgres import FakePostgres
from fakes.mcp_tools import call_tools

import nlp2sql
from nlp2sql import (
    DatabaseType,
    ProviderConfig,
    SchemaNotFoundException,
    create_and_initialize_service,
    create_query_service,
    create_repository,
    generate_sql_from_db,
)
from nlp2sql.adapters import mysql_repository
from nlp2sql.adapters.postgres_repository import SCHEMA_CACHE_VERSION, PostgreSQLRepository
from nlp2sql.adapters.redshift_adapter import RedshiftRepository
from nlp2sql.cli import cli
from nlp2sql.config.settings import settings
from nlp2sql.exceptions import (
    ConfigurationException,
    ProviderException,
    QueryGenerationException,
    SchemaException,
)
from nlp2sql.factories import RepositoryFactory
from nlp2sql.ports.schema_repository import SchemaMetadata, SchemaRepositoryPort, TableInfo
from nlp2sql.utils.storage import index_directory_name

POSTGRES_URL = "postgresql://reader:s3cret@db.example.com:5432/shop"
MYSQL_URL = "mysql://reader:s3cret@db.example.com:3306/shop"
REDSHIFT_URL = "redshift://reader:s3cret@cluster.example.com:5439/dev"
MISSING = "Schema 'nope' does not exist in database 'shop'. Available schemas: empty, public, sales"
NO_PUBLIC = "Schema 'public' does not exist in database 'shop'. Available schemas: sales"
UNREACHABLE = "Database initialization failed: connection refused"
EXAMPLES = [{"question": "How many users?", "sql": "SELECT COUNT(*) FROM users"}]


def _table(name: str) -> TableInfo:
    return TableInfo(
        name=name,
        schema="public",
        columns=[{"name": "id", "type": "integer", "nullable": False}],
        primary_keys=["id"],
        foreign_keys=[],
        indexes=[],
    )


class CountingAIProvider(MockAIProvider):
    """Counts the questions it is asked."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def generate_query(self, context: Any) -> Any:  # noqa: ANN401 - the port's types
        self.calls += 1
        return await super().generate_query(context)


def _no_examples_embedded() -> MockEmbeddingProvider:
    embeddings = MockEmbeddingProvider()
    embeddings.encode = AsyncMock(side_effect=AssertionError("examples embedded for a schema that is not there"))
    return embeddings


class FakeRepository:
    """A repository of ``tables``. initialize() fails with ``error``, get_tables() with ``read_error``."""

    def __init__(
        self,
        tables: list[TableInfo],
        schema_name: str = "public",
        error: Exception | None = None,
        read_error: Exception | None = None,
    ) -> None:
        self.database_url = POSTGRES_URL
        self.schema_name = schema_name
        self.tables = tables
        self.error = error
        self.read_error = read_error

    async def initialize(self) -> None:
        if self.error:
            raise self.error

    async def get_tables(self, schema_name: str | None = None, force_refresh: bool = False) -> list[TableInfo]:
        if self.read_error:
            raise self.read_error
        return list(self.tables)

    async def refresh_schema(self) -> None:
        return None


@pytest.fixture
def caches(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("NLP2SQL_EMBEDDINGS_DIR", str(tmp_path / "embeddings"))
    monkeypatch.setenv("NLP2SQL_EXAMPLES_DIR", str(tmp_path / "examples"))
    return tmp_path


def _written(caches: Path) -> list[Path]:
    """Everything under the cache directories, directories included."""
    return sorted(caches.rglob("*"))


def _files(caches: Path) -> list[Path]:
    return [path for path in _written(caches) if path.is_file()]


@pytest.fixture
def shop(monkeypatch: pytest.MonkeyPatch) -> FakePostgres:
    """Database 'shop' with schemas public and sales, and a schema 'empty' with no tables."""
    fake = FakePostgres(tables={"public": ["users"], "sales": ["orders"], "empty": []})
    monkeypatch.setattr(psycopg2, "connect", fake.connect)
    return fake


@pytest.fixture
def no_public(monkeypatch: pytest.MonkeyPatch) -> FakePostgres:
    """Database 'shop' whose only user schema is sales: the default schema, public, is gone."""
    fake = FakePostgres(tables={"sales": ["orders"]})
    monkeypatch.setattr(psycopg2, "connect", fake.connect)
    return fake


@pytest.fixture
def unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(**kwargs: Any) -> None:  # noqa: ANN401 - psycopg2.connect's parameters
        raise OSError("connection refused")

    monkeypatch.setattr(psycopg2, "connect", refuse)


async def _service(repository: FakeRepository, url: str = POSTGRES_URL, **kwargs: Any) -> CountingAIProvider:  # noqa: ANN401
    provider = CountingAIProvider()
    with patch.object(RepositoryFactory, "create", return_value=repository):
        await create_and_initialize_service(
            url,
            ai_provider=provider,
            embedding_provider=MockEmbeddingProvider(),
            schema_name=repository.schema_name,
            **kwargs,
        )
    return provider


# ── PostgreSQLRepository: the schema is checked where the tables are read ──


@pytest.mark.asyncio
async def test_initialize_tests_the_connection_only(no_public: FakePostgres) -> None:
    # As in 0.2.3: the repository's schema, "public" by default, is not looked up
    repository = PostgreSQLRepository(POSTGRES_URL)

    await repository.initialize()

    assert repository._initialized
    assert no_public.statements == ["SELECT 1"]


@pytest.mark.asyncio
async def test_get_tables_names_the_schemas_that_exist(shop: FakePostgres, caches: Path) -> None:
    with pytest.raises(SchemaNotFoundException) as raised:
        await PostgreSQLRepository(POSTGRES_URL, schema_name="nope").get_tables()

    assert str(raised.value) == MISSING
    assert raised.value.details == {
        "schema": "nope",
        "database": "shop",
        "available_schemas": ["empty", "public", "sales"],
    }
    # Nothing on disk, not even the directory of the tables cache
    assert _written(caches) == []


@pytest.mark.asyncio
async def test_a_schema_that_exists_is_looked_up_once(shop: FakePostgres) -> None:
    repository = PostgreSQLRepository(POSTGRES_URL, schema_name="empty")

    # An empty list is not cached, so the tables are read twice, but the schema is known
    assert await repository.get_tables() == []
    assert await repository.get_tables() == []

    assert shop.lookups() == 1


@pytest.mark.asyncio
async def test_get_tables_of_a_schema_that_does_not_exist_raises(no_public: FakePostgres, caches: Path) -> None:
    with pytest.raises(SchemaNotFoundException) as raised:
        await PostgreSQLRepository(POSTGRES_URL).get_tables()

    assert str(raised.value) == NO_PUBLIC
    # No tables cache: not even an empty one
    assert _files(caches) == []


@pytest.mark.asyncio
async def test_get_tables_of_an_empty_schema_is_an_empty_list(shop: FakePostgres, caches: Path) -> None:
    tables = await PostgreSQLRepository(POSTGRES_URL).get_tables(schema_name="empty")

    assert tables == []
    assert shop.lookups() == 1
    assert _files(caches) == []


@pytest.mark.asyncio
async def test_get_tables_that_finds_tables_does_not_look_the_schema_up(shop: FakePostgres, caches: Path) -> None:
    tables = await PostgreSQLRepository(POSTGRES_URL).get_tables(schema_name="sales")

    assert [table.name for table in tables] == ["orders"]
    assert shop.lookups() == 0


@pytest.mark.asyncio
async def test_an_unreachable_database_is_still_a_connection_error(unreachable: None) -> None:
    with pytest.raises(SchemaException, match=f"^{UNREACHABLE}$"):
        await PostgreSQLRepository(POSTGRES_URL).initialize()
    with pytest.raises(SchemaException, match=f"^{UNREACHABLE}$"):
        await PostgreSQLRepository(POSTGRES_URL).get_tables()

    # The lookup get_tables() makes when it finds no tables
    with pytest.raises(
        SchemaException, match=r"^Failed to check that schema 'public' exists: connection refused$"
    ) as raised:
        await PostgreSQLRepository(POSTGRES_URL)._ensure_schema("public")
    assert not isinstance(raised.value, SchemaNotFoundException)


# ── A database without the default schema works as in 0.2.3 ───────────


def test_validate_succeeds_on_a_database_without_public(no_public: FakePostgres) -> None:
    with patch("nlp2sql.cli.configured_providers", return_value=[]):
        result = CliRunner().invoke(cli, ["validate"], env={"DATABASE_URL": POSTGRES_URL})

    assert result.exit_code == 0, result.output
    assert "[OK] Database connection: Success" in result.output


@pytest.mark.asyncio
async def test_create_repository_returns_a_repository_on_a_database_without_public(no_public: FakePostgres) -> None:
    for repository in (
        await create_repository(POSTGRES_URL),
        await RepositoryFactory.create_and_initialize(POSTGRES_URL),
    ):
        assert isinstance(repository, PostgreSQLRepository)
        assert repository._initialized

    result = await (await create_repository(POSTGRES_URL)).execute_query("SELECT count(*) AS orders FROM sales.orders")
    assert result["results"] == [{"orders": 2}]
    assert no_public.lookups() == 0


@pytest.mark.asyncio
async def test_get_tables_of_another_schema_works_on_a_database_without_public(no_public: FakePostgres) -> None:
    repository = PostgreSQLRepository(POSTGRES_URL)

    tables = await repository.get_tables(schema_name="sales")

    assert [table.name for table in tables] == ["orders"]
    with pytest.raises(SchemaNotFoundException, match=f"^{NO_PUBLIC}$"):
        await repository.get_tables()


def test_mcp_tools_on_a_database_without_public(fake_openai: FakeOpenAI, tmp_path: Path) -> None:
    # The server's own path: _get_repository() -> create_repository() -> execute_query()
    results = call_tools(
        {
            "run_sql": ("run_sql", {"sql": "SELECT count(*) AS orders FROM sales.orders"}),
            "explore sales": ("explore_schema", {"schema": "sales"}),
            "explore public": ("explore_schema", {}),
            "ask public": ("ask_database", {"question": "How many orders?"}),
        },
        cwd=tmp_path,
        env={
            "NLP2SQL_DEFAULT_DB_URL": POSTGRES_URL,
            "NLP2SQL_LLM_BASE_URL": fake_openai.base_url,
            "NLP2SQL_EMBEDDINGS_DIR": str(tmp_path / "embeddings"),
            "NLP2SQL_EXAMPLES_DIR": str(tmp_path / "examples"),
        },
        setup="from fakes.fake_postgres import FakePostgres; FakePostgres().install()",
    )

    assert results["run_sql"]["results"] == [{"orders": 2}]
    assert [table["name"] for table in results["explore sales"]["tables"]] == ["orders"]
    for name in ("explore public", "ask public"):
        assert results[name]["error_type"] == "SchemaNotFoundException", name
        assert results[name]["error"] == NO_PUBLIC, name
    assert fake_openai.requests == []


# ── SchemaNotFoundException: caught as SchemaException and as QueryGenerationException ──


def test_schema_not_found_is_a_schema_and_a_query_generation_exception() -> None:
    assert issubclass(SchemaNotFoundException, SchemaException)
    assert issubclass(SchemaNotFoundException, QueryGenerationException)
    assert nlp2sql.SchemaNotFoundException is SchemaNotFoundException
    assert "SchemaNotFoundException" in nlp2sql.__all__


class ServerError(Exception):
    """Raised like a PyMySQL error: the server's error number, then its message."""


class _Cursor:
    def __enter__(self) -> "_Cursor":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, query: str, args: object = None) -> None:
        self.rows = [{"name": "shop"}] if "SCHEMATA" in query else [{"version": "8.4.0"}]

    def fetchall(self) -> list[dict[str, str]]:
        return self.rows


def _mysql_refusing_every_database(code: int) -> SimpleNamespace:
    """A stand-in for pymysql: a connection that names a database fails with ``code``."""

    def connect(**kwargs: Any) -> SimpleNamespace:  # noqa: ANN401 - mirrors pymysql.connect
        if "database" in kwargs:
            raise ServerError(code, f"database '{kwargs['database']}' refused")
        return SimpleNamespace(cursor=_Cursor, close=lambda: None)

    return SimpleNamespace(connect=connect, cursors=SimpleNamespace(DictCursor="DictCursor"))


def _connect(url: str, schema: str, provider: CountingAIProvider) -> Awaitable[Any]:
    return nlp2sql.connect(url, provider=provider, schema=schema, embedding_provider=MockEmbeddingProvider())


def _create_service(url: str, schema: str, provider: CountingAIProvider) -> Awaitable[Any]:
    return create_and_initialize_service(
        url, ai_provider=provider, schema_name=schema, embedding_provider=MockEmbeddingProvider()
    )


ENTRY_POINTS = [pytest.param(_connect, id="connect"), pytest.param(_create_service, id="create_and_initialize_service")]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", ENTRY_POINTS)
@pytest.mark.parametrize(
    "database",
    [
        pytest.param((POSTGRES_URL, "nope", None), id="postgres"),
        pytest.param((MYSQL_URL, "nope", 1049), id="mysql-1049-unknown-database"),
        pytest.param((MYSQL_URL, "nope", 1044), id="mysql-1044-access-denied"),
        # 0.2.3 raised QueryGenerationException for a MySQL URL whose database is wrong
        pytest.param(("mysql://reader:s3cret@db.example.com:3306/shoop", "public", 1049), id="mysql-url-database"),
    ],
)
async def test_a_missing_schema_is_caught_either_way(
    monkeypatch: pytest.MonkeyPatch,
    shop: FakePostgres,
    caches: Path,
    entry_point: Callable[[str, str, CountingAIProvider], Awaitable[Any]],
    database: tuple[str, str, int | None],
) -> None:
    url, schema, mysql_error = database
    if mysql_error is not None:
        monkeypatch.setattr(mysql_repository, "_load_driver", lambda: _mysql_refusing_every_database(mysql_error))
    provider = CountingAIProvider()

    caught = []
    for catch in (SchemaException, QueryGenerationException):
        try:
            await entry_point(url, schema, provider)
        except catch as error:
            caught.append(error)

    assert [type(error) for error in caught] == [SchemaNotFoundException, SchemaNotFoundException]
    assert "does not exist" in str(caught[0])
    assert "Available schemas: " in str(caught[0])
    assert provider.calls == 0
    assert _written(caches) == []


# ── create_and_initialize_service(): before any provider call ──────────


@pytest.mark.asyncio
async def test_a_missing_schema_fails_before_the_service_is_built(caches: Path) -> None:
    error = SchemaNotFoundException(MISSING, {"schema": "nope", "available_schemas": ["empty", "public", "sales"]})
    provider = CountingAIProvider()

    with (
        patch.object(RepositoryFactory, "create", return_value=FakeRepository([], "nope", read_error=error)),
        pytest.raises(SchemaNotFoundException) as raised,
    ):
        await create_and_initialize_service(POSTGRES_URL, ai_provider=provider, schema_name="nope")

    # Not wrapped in "Service initialization failed": the message reaches the user as it is
    assert raised.value is error
    assert provider.calls == 0
    assert _written(caches) == []


@pytest.mark.asyncio
async def test_an_unreachable_database_is_raised_as_in_0_2_3(caches: Path) -> None:
    # A patch release keeps the exception code catches: QueryGenerationException, as 0.2.3
    # raised it from the service's initialize(), with the repository's error as the cause
    error = SchemaException(UNREACHABLE)
    provider = CountingAIProvider()

    with (
        patch.object(RepositoryFactory, "create", return_value=FakeRepository([], error=error)),
        pytest.raises(QueryGenerationException) as raised,
    ):
        await create_and_initialize_service(POSTGRES_URL, ai_provider=provider)

    assert str(raised.value) == f"Service initialization failed: {UNREACHABLE}"
    assert raised.value.__cause__ is error
    assert not isinstance(raised.value, SchemaException)
    assert provider.calls == 0
    assert _written(caches) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("examples", [None, EXAMPLES], ids=["without-examples", "with-examples"])
async def test_connect_raises_an_unreachable_database_as_in_0_2_3(
    unreachable: None, caches: Path, examples: list[dict[str, str]] | None
) -> None:
    # 0.2.3's exception, message and cause. With examples the first connection is the
    # connection test of a short-lived repository, before the examples are embedded
    with pytest.raises(QueryGenerationException) as raised:
        await nlp2sql.connect(
            POSTGRES_URL, provider=CountingAIProvider(), embedding_provider=_no_examples_embedded(), examples=examples
        )

    assert str(raised.value) == f"Service initialization failed: {UNREACHABLE}"
    assert type(raised.value.__cause__) is SchemaException
    assert str(raised.value.__cause__) == UNREACHABLE
    assert _written(caches) == []


@pytest.mark.asyncio
async def test_a_failed_table_read_is_raised_as_in_0_2_3(caches: Path) -> None:
    # 0.2.3 read the tables in SchemaManager.initialize(), which said "Schema initialization failed"
    repository = FakeRepository(
        [_table("users")], read_error=SchemaException("Failed to fetch tables: permission denied")
    )

    with pytest.raises(QueryGenerationException) as raised:
        await _service(repository)

    assert str(raised.value) == (
        "Service initialization failed: Schema initialization failed: Failed to fetch tables: permission denied"
    )
    assert type(raised.value.__cause__) is SchemaException
    assert not isinstance(raised.value, SchemaException)


@pytest.mark.asyncio
async def test_a_schema_with_no_tables_is_an_error(caches: Path) -> None:
    with pytest.raises(SchemaException, match=r"^Schema 'empty' has no tables: there is nothing to ask about$"):
        await _service(FakeRepository([], "empty"))


@pytest.mark.asyncio
async def test_an_empty_postgres_schema_is_not_reported_missing(shop: FakePostgres, caches: Path) -> None:
    with pytest.raises(SchemaException) as raised:
        await create_and_initialize_service(
            POSTGRES_URL,
            ai_provider=CountingAIProvider(),
            schema_name="empty",
            embedding_provider=MockEmbeddingProvider(),
        )

    assert type(raised.value) is SchemaException
    assert str(raised.value) == "Schema 'empty' has no tables: there is nothing to ask about"


@pytest.mark.asyncio
async def test_on_redshift_no_tables_may_mean_no_schema(caches: Path) -> None:
    with pytest.raises(SchemaException) as raised:
        await _service(FakeRepository([], "dwh_data_share_llm"), url=REDSHIFT_URL)

    assert str(raised.value) == (
        "Schema 'dwh_data_share_llm' has no tables that this user can see, or does not exist: "
        "there is nothing to ask about"
    )


@pytest.mark.asyncio
async def test_filters_that_remove_every_table_are_an_error(caches: Path) -> None:
    repository = FakeRepository([_table("users"), _table("orders")])

    with pytest.raises(SchemaException) as raised:
        await _service(repository, schema_filters={"include_tables": ["customers"]})

    assert str(raised.value) == (
        "No table of schema 'public' is left after the schema filters (2 before filtering): "
        "there is nothing to ask about"
    )


@pytest.mark.asyncio
async def test_tables_excluded_by_default_are_named_with_the_way_to_keep_them(caches: Path) -> None:
    # No filter of the user's: SchemaManager excludes tables named like system tables
    repository = FakeRepository([_table("sys_users"), _table("sql_orders")])

    with pytest.raises(SchemaException) as raised:
        await _service(repository)

    assert str(raised.value) == (
        "No table of schema 'public' is left after system tables are excluded (2 before): "
        "there is nothing to ask about. Tables whose names start with pg_, sql_, information_schema, "
        "sys_, sqlite_, mysql. or performance_schema are excluded by default; "
        'schema_filters={"exclude_system_tables": False} keeps them '
        "(CLI: --schema-filters '{\"exclude_system_tables\": false}')"
    )
    # The way it names keeps them
    await _service(repository, schema_filters={"exclude_system_tables": False})


@pytest.mark.asyncio
async def test_filters_of_the_user_with_tables_excluded_by_default(caches: Path) -> None:
    repository = FakeRepository([_table("users"), _table("sys_audit")])

    with pytest.raises(SchemaException) as raised:
        await _service(repository, schema_filters={"exclude_tables": ["users"]})

    message = str(raised.value)
    assert message.startswith("No table of schema 'public' is left after the schema filters (2 before filtering)")
    assert 'adding "exclude_system_tables": False to schema_filters keeps them' in message
    # The way it names keeps sys_audit and the user's own filter
    await _service(repository, schema_filters={"exclude_tables": ["users"], "exclude_system_tables": False})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("names", "filters"),
    [
        (["sys_users", "orders"], {"include_tables": ["sys_users"], "exclude_system_tables": True}),
        (["sys_users"], {"exclude_system_tables": "false"}),
    ],
)
async def test_exclude_system_tables_set_by_the_user_is_named(caches: Path, names: list, filters: dict) -> None:
    repository = FakeRepository([_table(name) for name in names])

    with pytest.raises(SchemaException) as raised:
        await _service(repository, schema_filters=filters)

    assert "are excluded by exclude_system_tables; " in str(raised.value)


@pytest.mark.asyncio
async def test_filters_of_the_wrong_type_are_raised_as_in_0_2_3(caches: Path) -> None:
    with pytest.raises(QueryGenerationException) as raised:
        await _service(FakeRepository([_table("users")]), schema_filters={"include_tables": 5})

    assert str(raised.value).startswith("Service initialization failed: Schema initialization failed: ")
    assert isinstance(raised.value.__cause__, SchemaException)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filters",
    [
        {"include_tables": ["customers"]},
        {"include_schemas": ["other"]},
        {"exclude_tables": ["users", "sys_audit"]},
        {"exclude_schemas": ["public"]},
    ],
)
async def test_filters_of_the_user_that_keep_nothing_anyway_get_no_hint(caches: Path, filters: dict) -> None:
    # Keeping the tables named like system tables would keep none of them either
    repository = FakeRepository([_table("users"), _table("sys_audit")])

    with pytest.raises(SchemaException) as raised:
        await _service(repository, schema_filters=filters)

    assert str(raised.value) == (
        "No table of schema 'public' is left after the schema filters (2 before filtering): "
        "there is nothing to ask about"
    )


@pytest.mark.asyncio
async def test_filters_that_remove_every_table_are_checked_before_anything_is_indexed(caches: Path) -> None:
    repository = FakeRepository([_table("users")])

    with pytest.raises(SchemaException, match="left after the schema filters"):
        await _service(repository, schema_filters={"include_tables": ["customers"]})

    assert _files(caches) == []


@pytest.mark.asyncio
async def test_a_schema_with_tables_gives_a_service_as_before(caches: Path) -> None:
    provider = await _service(FakeRepository([_table("users")]))

    assert provider.calls == 0


# ── A configuration error: 0.2.3's exception, before the database is reached ──


ANTHROPIC = ProviderConfig(provider="anthropic", api_key="sk-ant-test")


@pytest.fixture
def no_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """No OpenAI key, and no Anthropic SDK."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(settings, "openai_api_key", None)
    monkeypatch.setitem(sys.modules, "anthropic", None)
    monkeypatch.delitem(sys.modules, "nlp2sql.adapters.anthropic_adapter", raising=False)


async def _initialize_a_query_service() -> None:
    service = create_query_service(POSTGRES_URL, schema_name="nope")
    await service.initialize(DatabaseType.POSTGRES)


CONFIGURATION_ERRORS = [
    pytest.param(lambda: nlp2sql.connect(POSTGRES_URL, schema="nope"), ProviderException, id="connect-no-key"),
    pytest.param(
        lambda: nlp2sql.connect(
            POSTGRES_URL, schema="nope", embedding_provider=_no_examples_embedded(), examples=EXAMPLES
        ),
        ProviderException,
        id="connect-with-examples-no-key",
    ),
    pytest.param(
        lambda: nlp2sql.connect(
            POSTGRES_URL, provider=ANTHROPIC, schema="nope", embedding_provider=MockEmbeddingProvider()
        ),
        ImportError,
        id="connect-no-sdk",
    ),
    pytest.param(
        lambda: nlp2sql.connect(
            POSTGRES_URL,
            provider=ANTHROPIC,
            schema="nope",
            embedding_provider=_no_examples_embedded(),
            examples=EXAMPLES,
        ),
        ImportError,
        id="connect-with-examples-no-sdk",
    ),
    pytest.param(
        lambda: create_and_initialize_service(POSTGRES_URL, schema_name="nope"),
        ProviderException,
        id="create_and_initialize_service-no-key",
    ),
    pytest.param(
        lambda: create_and_initialize_service(POSTGRES_URL, ai_provider="nosuch", schema_name="nope"),
        NotImplementedError,
        id="create_and_initialize_service-unknown-provider",
    ),
    pytest.param(
        lambda: create_and_initialize_service(
            POSTGRES_URL, ai_provider=CountingAIProvider(), api_key="sk-test", schema_name="nope"
        ),
        ValueError,
        id="create_and_initialize_service-ready-provider-and-key",
    ),
    pytest.param(
        lambda: generate_sql_from_db(POSTGRES_URL, "How many users?", schema_name="nope"),
        ProviderException,
        id="generate_sql_from_db-no-key",
    ),
    pytest.param(_initialize_a_query_service, ProviderException, id="create_query_service-no-key"),
    # The embedding provider is part of the configuration too: 0.2.3 created it before the
    # service reached the database
    pytest.param(
        lambda: create_and_initialize_service(
            POSTGRES_URL,
            provider_config=ProviderConfig(provider="openai", api_key="sk-test"),
            embedding_provider_type="nosuch",
            schema_name="nope",
        ),
        ValueError,
        id="create_and_initialize_service-unknown-embedding-provider",
    ),
    pytest.param(
        lambda: create_and_initialize_service(
            POSTGRES_URL, ai_provider=CountingAIProvider(), embedding_provider_type="openai", schema_name="nope"
        ),
        ProviderException,
        id="create_and_initialize_service-no-embedding-key",
    ),
    pytest.param(
        lambda: generate_sql_from_db(
            POSTGRES_URL, "How many users?", api_key="sk-test", schema_name="nope", embedding_provider_type="nosuch"
        ),
        ValueError,
        id="generate_sql_from_db-unknown-embedding-provider",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("call", "expected"), CONFIGURATION_ERRORS)
async def test_a_configuration_error_is_raised_before_the_database_is_reached(
    no_provider: None,
    shop: FakePostgres,
    caches: Path,
    call: Callable[[], Awaitable[Any]],
    expected: type[Exception],
) -> None:
    # The schema does not exist either: reaching the database first would raise
    # SchemaNotFoundException instead of what 0.2.3 raised, after two connections
    with pytest.raises(expected) as raised:
        await call()

    assert not isinstance(raised.value, SchemaException)
    assert shop.connections == 0
    assert _written(caches) == []


UNREADABLE_POSTGRES_URL = "postgresql://reader:s3cret@db.example.com:notaport/shop"
SQLITE_URL = "sqlite:///shop.db"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "expected"),
    [
        pytest.param(nlp2sql.connect, ConfigurationException, id="connect"),
        pytest.param(
            lambda url: nlp2sql.connect(url, embedding_provider=_no_examples_embedded(), examples=EXAMPLES),
            ConfigurationException,
            id="connect-with-examples",
        ),
        pytest.param(create_and_initialize_service, ConfigurationException, id="service"),
        pytest.param(
            lambda url: generate_sql_from_db(url, "How many users?"), ConfigurationException, id="generate_sql"
        ),
        pytest.param(lambda _: nlp2sql.connect(SQLITE_URL), NotImplementedError, id="connect-sqlite"),
        pytest.param(
            lambda _: nlp2sql.connect(SQLITE_URL, embedding_provider=_no_examples_embedded(), examples=EXAMPLES),
            NotImplementedError,
            id="connect-sqlite-with-examples",
        ),
        pytest.param(lambda _: create_and_initialize_service(SQLITE_URL), NotImplementedError, id="service-sqlite"),
    ],
)
async def test_a_database_url_that_cannot_be_used_is_reported_before_the_provider(
    no_provider: None,
    shop: FakePostgres,
    caches: Path,
    call: Callable[[str], Awaitable[Any]],
    expected: type[Exception],
) -> None:
    # Two configuration errors at once, a URL that cannot be used and no API key: 0.2.3
    # built the repository before the provider, and reported the URL
    with pytest.raises(expected):
        await call(UNREADABLE_POSTGRES_URL)

    assert shop.connections == 0
    assert _written(caches) == []


@pytest.mark.parametrize(
    "examples",
    [
        pytest.param([], id="without-examples"),
        pytest.param(["--examples-json", json.dumps(EXAMPLES)], id="with-examples"),
    ],
)
@pytest.mark.usefixtures("no_provider")
def test_query_resolves_the_provider_before_the_database(
    monkeypatch: pytest.MonkeyPatch,
    shop: FakePostgres,
    fake_openai: FakeOpenAI,
    caches: Path,
    examples: list[str],
) -> None:
    # The examples' embeddings come from the fake OpenAI API: none is asked for
    monkeypatch.setattr(settings, "openai_api_key", "sk-test")

    result = _query("--schema", "nope", "--provider", "anthropic", "--embedding-provider", "openai", *examples)

    assert result.exit_code == 1
    assert "anthropic" in result.stderr
    assert "does not exist" not in result.stderr
    assert shop.connections == 0
    assert fake_openai.requests == []
    assert _written(caches) == []


def test_query_creates_the_embedding_provider_before_the_database(
    monkeypatch: pytest.MonkeyPatch, shop: FakePostgres, fake_openai: FakeOpenAI, caches: Path
) -> None:
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)

    result = _query("--schema", "nope", "--embedding-provider", "local")

    assert result.exit_code == 1
    assert "sentence-transformers is not installed" in result.stderr
    assert "does not exist" not in result.stderr
    assert shop.connections == 0
    assert fake_openai.requests == []
    assert _written(caches) == []


def test_mcp_tools_resolve_the_provider_before_the_database(tmp_path: Path) -> None:
    results = call_tools(
        {
            "ask_database": ("ask_database", {"question": "How many users?", "schema": "nope"}),
            "explain_sql": ("explain_sql", {"sql": "SELECT 1", "schema": "nope"}),
        },
        cwd=tmp_path,
        env={
            "NLP2SQL_DEFAULT_DB_URL": POSTGRES_URL,
            # Never sent: the SDK is missing
            "ANTHROPIC_API_KEY": "sk-ant-test",
            "NLP2SQL_EMBEDDINGS_DIR": str(tmp_path / "embeddings"),
            "NLP2SQL_EXAMPLES_DIR": str(tmp_path / "examples"),
        },
        setup=(
            "import sys\n"
            "sys.modules['anthropic'] = None\n"
            "import psycopg2\n"
            "def refuse(**kwargs):\n"
            "    raise AssertionError('the database was reached')\n"
            "psycopg2.connect = refuse\n"
        ),
    )

    for name, result in results.items():
        assert result["error_type"] == "ModuleNotFoundError", (name, result)
        assert "anthropic" in result["error"], name


# ── Redshift: no existence check ────────────────────────────────────────


class FakeRedshiftConnection:
    """Every query answers one row with a count of 0, as for a schema with no tables."""

    def __init__(self) -> None:
        self.statements: list[str] = []
        # Connected to nothing, for the client's limit to watch
        self._socket = socket.socket()

    def fileno(self) -> int:
        return self._socket.fileno()

    def cursor(self, **kwargs: Any) -> "FakeRedshiftConnection":  # noqa: ANN401 - psycopg2's cursor_factory
        return self

    def execute(self, query: str, params: tuple = ()) -> None:
        self.statements.append(query)

    def fetchall(self) -> list[dict[str, int]]:
        return [{"cnt": 0}]

    def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_redshift_does_not_ask_pg_namespace() -> None:
    # A datashare schema need not be in pg_namespace (connect()'s own example uses one)
    repository = RedshiftRepository(REDSHIFT_URL, schema_name="dwh_data_share_llm")
    connection = FakeRedshiftConnection()

    with patch.object(repository, "_get_connection", return_value=connection):
        await repository.initialize()

    assert repository._initialized
    assert not hasattr(repository, "_ensure_schema")
    assert not [statement for statement in connection.statements if "pg_namespace" in statement]


# ── initialize() runs once per repository, as in 0.2.3 ─────────────────


INSTANCES: list["CountingRepository"] = []


class CountingRepository(SchemaRepositoryPort):
    """A registered repository that counts its instances and records the methods called on it."""

    def __init__(self, database_url: str, schema_name: str = "public") -> None:
        self.database_url = database_url
        self.schema_name = schema_name
        self.calls: list[str] = []
        INSTANCES.append(self)

    @property
    def initialized(self) -> int:
        return self.calls.count("initialize")

    async def initialize(self) -> None:
        self.calls.append("initialize")

    async def get_tables(self, schema_name: str | None = None, force_refresh: bool = False) -> list[TableInfo]:
        self.calls.append("get_tables")
        return [_table("users")]

    async def get_table_info(self, table_name: str, schema_name: str | None = None) -> TableInfo:
        self.calls.append("get_table_info")
        return _table(table_name)

    async def search_tables(self, pattern: str) -> list[TableInfo]:
        self.calls.append("search_tables")
        return [_table("users")]

    async def get_related_tables(self, table_name: str) -> list[TableInfo]:
        self.calls.append("get_related_tables")
        return []

    async def get_schema_metadata(self) -> SchemaMetadata:
        self.calls.append("get_schema_metadata")
        raise NotImplementedError

    async def refresh_schema(self) -> None:
        self.calls.append("refresh_schema")

    async def get_table_sample_data(self, table_name: str, limit: int = 5) -> list[dict[str, Any]]:
        self.calls.append("get_table_sample_data")
        return []

    async def execute_query(self, sql: str, limit: int = 100, timeout_seconds: int = 30) -> dict[str, Any]:
        self.calls.append("execute_query")
        return {"results": [], "columns": [], "row_count": 0, "execution_time_ms": 0}


class RepositoryWithMethodsOfItsOwn(CountingRepository):
    """A user's repository with methods the port does not have, such as one that creates its schema."""

    async def ensure_schema_exists(self) -> None:
        self.calls.append("ensure_schema_exists")

    async def check_schema(self) -> None:
        self.calls.append("check_schema")


@pytest.fixture
def registered(request: pytest.FixtureRequest) -> Iterator[None]:
    INSTANCES.clear()
    RepositoryFactory.register(DatabaseType.SQLITE, request.param)
    yield
    RepositoryFactory.unregister(DatabaseType.SQLITE)
    INSTANCES.clear()


def _sqlite(**kwargs: Any) -> dict[str, Any]:  # noqa: ANN401 - connect()'s arguments
    return {"database_type": DatabaseType.SQLITE, "embedding_provider": MockEmbeddingProvider(), **kwargs}


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [CountingRepository], indirect=True)
async def test_a_registered_repository_is_initialized_once(registered: None, caches: Path) -> None:
    await create_and_initialize_service("sqlite:///shop.db", ai_provider=CountingAIProvider(), **_sqlite())
    assert [repository.initialized for repository in INSTANCES] == [1]

    # Not built for the examples: one repository, as in 0.2.3
    INSTANCES.clear()
    await nlp2sql.connect("sqlite:///shop.db", provider=CountingAIProvider(), **_sqlite(examples=EXAMPLES))
    assert [repository.initialized for repository in INSTANCES] == [1]

    # The service's own initialize() still initializes the repository
    INSTANCES.clear()
    service = create_query_service("sqlite:///shop.db", ai_provider=CountingAIProvider(), **_sqlite())
    await service.initialize(DatabaseType.SQLITE)
    assert [repository.initialized for repository in INSTANCES] == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [RepositoryWithMethodsOfItsOwn], indirect=True)
async def test_a_registered_repository_is_asked_through_the_port_only(registered: None, caches: Path) -> None:
    # Its schema is checked through get_tables(), which SchemaManager calls in 0.2.3 too.
    # initialize() is the one method outside the port that 0.2.3 called when it was there
    asked = set(SchemaRepositoryPort.__abstractmethods__) | {"initialize"}

    await create_and_initialize_service("sqlite:///shop.db", ai_provider=CountingAIProvider(), **_sqlite())
    nlp = await nlp2sql.connect("sqlite:///shop.db", provider=CountingAIProvider(), **_sqlite(examples=EXAMPLES))
    await nlp.ask("How many users?")

    assert [repository.initialized for repository in INSTANCES] == [1, 1]
    for repository in INSTANCES:
        assert "get_tables" in repository.calls
        assert set(repository.calls) <= asked, repository.calls


class PooledPostgreSQLRepository(PostgreSQLRepository):
    """A subclass whose connections come from a "pool" that initialize() opens."""

    def __init__(self, connection_string: str, schema_name: str = "public") -> None:
        super().__init__(connection_string, schema_name)
        self.pools_opened = 0
        self._pool: object | None = None
        POOLED.append(self)

    async def initialize(self) -> None:
        if not self._initialized:
            self.pools_opened += 1
            self._pool = object()
        await super().initialize()

    def _get_connection(self) -> Any:  # noqa: ANN401 - psycopg2's connection
        assert self._pool is not None, "a connection before initialize() opened the pool"
        return super()._get_connection()


POOLED: list[PooledPostgreSQLRepository] = []


@pytest.fixture
def pooled_postgres() -> Iterator[None]:
    POOLED.clear()
    # The defaults first: registered later, they would replace this one
    RepositoryFactory.get_registered_types()
    RepositoryFactory.register(DatabaseType.POSTGRES, PooledPostgreSQLRepository)
    yield
    RepositoryFactory.register(DatabaseType.POSTGRES, PostgreSQLRepository)
    POOLED.clear()


@pytest.mark.asyncio
async def test_a_registered_subclass_that_opens_a_pool_works_with_examples(
    shop: FakePostgres, caches: Path, pooled_postgres: None
) -> None:
    # Its get_tables() connects: it worked with connect(examples=...) in 0.2.3, and must not
    # be built and asked for its tables before its initialize() opens the pool
    await nlp2sql.connect(
        POSTGRES_URL, provider=CountingAIProvider(), embedding_provider=MockEmbeddingProvider(), examples=EXAMPLES
    )
    assert [repository.pools_opened for repository in POOLED] == [1]
    # A schema with tables is not looked up
    assert shop.lookups() == 0

    POOLED.clear()
    with pytest.raises(SchemaNotFoundException, match=f"^{MISSING}$"):
        await nlp2sql.connect(
            POSTGRES_URL,
            provider=CountingAIProvider(),
            schema="nope",
            embedding_provider=MockEmbeddingProvider(),
            examples=EXAMPLES,
        )
    assert [repository.pools_opened for repository in POOLED] == [1]


class OtherSchemaTables(PostgreSQLRepository):
    """Reads the tables of schema sales, whatever its schema: it overrides get_tables()."""

    async def get_tables(self, schema_name: str | None = None, force_refresh: bool = False) -> list[TableInfo]:
        return await super().get_tables("sales", force_refresh)


class OtherSchemaBulk(PostgreSQLRepository):
    """Reads the tables of schema sales, whatever its schema: it overrides _get_tables_bulk()."""

    async def _get_tables_bulk(self, schema: str) -> list[TableInfo]:
        return await super()._get_tables_bulk("sales")


@pytest.fixture
def subclass(request: pytest.FixtureRequest) -> Iterator[None]:
    # The defaults first: registered later, they would replace this one
    RepositoryFactory.get_registered_types()
    RepositoryFactory.register(DatabaseType.POSTGRES, request.param)
    yield
    RepositoryFactory.register(DatabaseType.POSTGRES, PostgreSQLRepository)


@pytest.mark.asyncio
@pytest.mark.parametrize("subclass", [OtherSchemaTables, OtherSchemaBulk], indirect=True)
@pytest.mark.parametrize("examples", [None, EXAMPLES], ids=["without-examples", "with-examples"])
async def test_a_subclass_that_reads_its_tables_elsewhere_works_as_in_0_2_3(
    no_public: FakePostgres, caches: Path, subclass: None, examples: list[dict[str, str]] | None
) -> None:
    # Schema "public" does not exist, but the subclass reads its tables elsewhere. The
    # schema is checked through its get_tables(), so it works as in 0.2.3
    provider = CountingAIProvider()
    nlp = await nlp2sql.connect(
        POSTGRES_URL, provider=provider, embedding_provider=MockEmbeddingProvider(), examples=examples
    )
    await nlp.ask("How many orders?")

    assert [table.name for table in await nlp._service.schema_manager.get_tables()] == ["orders"]
    assert provider.calls == 1
    assert no_public.lookups() == 0


def _reset(fake: FakePostgres) -> None:
    fake.connections = 0
    fake.statements.clear()


@pytest.mark.asyncio
async def test_postgres_opens_the_connections_of_0_2_3(shop: FakePostgres, caches: Path) -> None:
    # As in 0.2.3: the connection test of initialize(), then the tables, read once and kept
    # in the disk cache. They are read before the service is built, and SchemaManager reads
    # them again from that cache. A schema with tables is never looked up in pg_namespace
    nlp = await nlp2sql.connect(POSTGRES_URL, provider=CountingAIProvider(), embedding_provider=MockEmbeddingProvider())
    await nlp.ask("How many users?")
    assert (shop.connections, shop.statements.count("SELECT 1"), shop.lookups()) == (2, 1, 0)

    # With the tables cached: the connection test only
    _reset(shop)
    await create_and_initialize_service(
        POSTGRES_URL, ai_provider=CountingAIProvider(), embedding_provider=MockEmbeddingProvider()
    )
    assert (shop.connections, shop.statements) == (1, ["SELECT 1"])


def _bulk_reads(fake: FakePostgres) -> int:
    return len([statement for statement in fake.statements if "WITH table_info AS" in statement])


@pytest.mark.asyncio
async def test_a_due_refresh_reads_the_tables_once(
    monkeypatch: pytest.MonkeyPatch, shop: FakePostgres, caches: Path
) -> None:
    nlp = await nlp2sql.connect(POSTGRES_URL, provider=CountingAIProvider(), embedding_provider=MockEmbeddingProvider())
    await nlp.ask("How many users?")

    # Every start refreshes the tables. 0.2.3 tested the connection, dropped the cached
    # tables and read them again for the first question: two connections, one read
    _reset(shop)
    monkeypatch.setattr(settings, "schema_refresh_interval_hours", 0)
    nlp = await nlp2sql.connect(POSTGRES_URL, provider=CountingAIProvider(), embedding_provider=MockEmbeddingProvider())
    await nlp.ask("How many users?")

    assert (shop.connections, _bulk_reads(shop), shop.statements.count("SELECT 1")) == (2, 1, 1)


@pytest.mark.asyncio
async def test_with_examples_a_short_lived_repository_reads_the_tables_first(shop: FakePostgres, caches: Path) -> None:
    # Its connection test is the one connection more than 0.2.3: the service's repository,
    # built after the examples are embedded, tests its own and finds the tables cached
    await nlp2sql.connect(
        POSTGRES_URL,
        provider=CountingAIProvider(),
        schema="sales",
        embedding_provider=MockEmbeddingProvider(),
        examples=EXAMPLES,
    )

    connections = (shop.connections, shop.statements.count("SELECT 1"), _bulk_reads(shop), shop.lookups())
    assert connections == (3, 2, 1, 0)


class PortOnlyRepository(SchemaRepositoryPort):
    """The methods of the port and nothing else: the port does not require initialize()."""

    def __init__(self, database_url: str, schema_name: str = "public") -> None:
        self.database_url = database_url

    async def get_tables(self, schema_name: str | None = None) -> list[TableInfo]:
        return [_table("users")]

    async def get_table_info(self, table_name: str, schema_name: str | None = None) -> TableInfo:
        return _table(table_name)

    async def search_tables(self, pattern: str) -> list[TableInfo]:
        return [_table("users")]

    async def get_related_tables(self, table_name: str) -> list[TableInfo]:
        return []

    async def get_schema_metadata(self) -> SchemaMetadata:
        raise NotImplementedError

    async def refresh_schema(self) -> None:
        return None

    async def get_table_sample_data(self, table_name: str, limit: int = 5) -> list[dict[str, Any]]:
        return []

    async def execute_query(self, sql: str, limit: int = 100, timeout_seconds: int = 30) -> dict[str, Any]:
        return {"results": [], "columns": [], "row_count": 0, "execution_time_ms": 0}


@pytest.fixture
def port_only_repository() -> Iterator[None]:
    RepositoryFactory.register(DatabaseType.SQLITE, PortOnlyRepository)
    yield
    RepositoryFactory.unregister(DatabaseType.SQLITE)


@pytest.mark.asyncio
async def test_a_registered_repository_without_initialize_still_works(caches: Path, port_only_repository: None) -> None:
    # The README offers RepositoryFactory.register() for another database, and one without
    # initialize() worked with connect() in 0.2.3
    nlp = await nlp2sql.connect(
        "sqlite:///shop.db",
        provider=CountingAIProvider(),
        **_sqlite(examples=EXAMPLES),
    )

    assert [table.name for table in await nlp._service.schema_manager.get_tables()] == ["users"]


# ── connect(): the examples are embedded only for a schema that exists ──


@pytest.mark.asyncio
async def test_connect_checks_the_schema_before_it_embeds_the_examples(shop: FakePostgres, caches: Path) -> None:
    with pytest.raises(SchemaNotFoundException, match=f"^{MISSING}$"):
        await nlp2sql.connect(
            POSTGRES_URL,
            provider=ProviderConfig(provider="openai", api_key="sk-test"),
            schema="nope",
            embedding_provider=_no_examples_embedded(),
            examples=EXAMPLES,
        )

    assert _written(caches) == []


@pytest.mark.asyncio
async def test_connect_refuses_a_schema_with_no_tables_before_it_embeds_the_examples(
    shop: FakePostgres, caches: Path
) -> None:
    with pytest.raises(SchemaException, match=r"^Schema 'empty' has no tables: there is nothing to ask about$"):
        await nlp2sql.connect(
            POSTGRES_URL,
            provider=CountingAIProvider(),
            schema="empty",
            embedding_provider=_no_examples_embedded(),
            examples=EXAMPLES,
        )

    assert _files(caches) == []


# ── The CLI ─────────────────────────────────────────────────────────────


def _query(*args: str) -> Any:  # noqa: ANN401 - click's Result
    return CliRunner().invoke(
        cli,
        [
            "query",
            "--database-url",
            POSTGRES_URL,
            "--question",
            "How many users?",
            "--api-key",
            "sk-test",
            *args,
        ],
    )


def test_query_fails_before_the_provider_is_called(shop: FakePostgres, fake_openai: FakeOpenAI, caches: Path) -> None:
    result = _query("--schema", "nope", "--embedding-provider", "none")

    assert result.exit_code == 1
    assert result.stderr == f"[ERROR] Application Error: {MISSING}\n"
    assert fake_openai.requests == []
    assert _written(caches) == []


def test_query_with_examples_checks_the_schema_first(shop: FakePostgres, caches: Path) -> None:
    # The embedding provider is created first, as in 0.2.3 (that calls nothing), and used
    # only for a schema that exists
    with (
        patch("nlp2sql.create_embedding_provider", return_value=_no_examples_embedded()),
        patch("nlp2sql.cli.create_and_initialize_service", new_callable=AsyncMock) as create_service,
    ):
        result = _query("--schema", "nope", "--examples-json", '[{"question": "How many users?", "sql": "SELECT 1"}]')

    assert result.exit_code == 1
    assert MISSING in result.stderr
    create_service.assert_not_awaited()
    assert _written(caches) == []


@pytest.mark.parametrize("output_format", ["summary", "table", "json", "csv"])
def test_inspect_fails_in_every_format(shop: FakePostgres, caches: Path, output_format: str) -> None:
    result = CliRunner().invoke(
        cli, ["inspect", "--database-url", POSTGRES_URL, "--schema", "nope", "--format", output_format]
    )

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == f"[ERROR] Application Error: {MISSING}\n"
    assert _files(caches) == []


def _cache_an_empty_list_as_0_2_3_did(schema: str) -> Path:
    """What 0.2.3 left on disk after `--schema nope`: an empty table list, in the current format."""
    path = PostgreSQLRepository(POSTGRES_URL, schema)._get_tables_cache_path(schema)
    cache = {
        "tables": [],
        "created_at": datetime.now(),
        "schema_name": schema,
        "table_count": 0,
        "version": SCHEMA_CACHE_VERSION,
    }
    path.write_bytes(pickle.dumps(cache))
    return path


def test_an_empty_list_cached_by_0_2_3_does_not_hide_a_missing_schema(shop: FakePostgres, caches: Path) -> None:
    path = _cache_an_empty_list_as_0_2_3_did("nope")

    # inspect reads the tables cache as it finds it: the empty list is not read back
    result = CliRunner().invoke(cli, ["inspect", "--database-url", POSTGRES_URL, "--schema", "nope"])
    assert result.exit_code == 1
    assert result.stderr == f"[ERROR] Application Error: {MISSING}\n"
    assert _files(caches) == [path]

    # query refreshes the tables first, as 0.2.3 did on a start without a schema index
    result = _query("--schema", "nope", "--embedding-provider", "none")
    assert result.exit_code == 1
    assert result.stderr == f"[ERROR] Application Error: {MISSING}\n"
    assert _files(caches) == []


def _record_a_refresh_as_0_2_3_did(caches: Path, schema: str) -> None:
    """The refresh time 0.2.3's SchemaManager wrote next to the schema index of ``schema``."""
    index = caches / "embeddings" / index_directory_name(POSTGRES_URL, schema)
    index.mkdir(parents=True, exist_ok=True)
    metadata = {"last_refresh": datetime.now().isoformat(), "refresh_interval_hours": 24}
    (index / "schema_metadata.pkl").write_bytes(pickle.dumps(metadata))


@pytest.mark.asyncio
async def test_an_empty_list_cached_by_0_2_3_is_read_again_when_no_refresh_is_due(
    shop: FakePostgres, caches: Path
) -> None:
    # Within NLP2SQL_SCHEMA_REFRESH_HOURS of a 0.2.3 run nothing refreshes the tables: the
    # empty list it cached must not be taken for the schema's tables
    for schema in ("nope", "empty"):
        _cache_an_empty_list_as_0_2_3_did(schema)
        _record_a_refresh_as_0_2_3_did(caches, schema)
    # Tables created in the empty schema since then
    shop.tables["empty"] = ["items"]

    with pytest.raises(SchemaNotFoundException, match=f"^{MISSING}$"):
        await nlp2sql.connect(
            POSTGRES_URL, provider=CountingAIProvider(), schema="nope", embedding_provider=MockEmbeddingProvider()
        )
    nlp = await nlp2sql.connect(
        POSTGRES_URL, provider=CountingAIProvider(), schema="empty", embedding_provider=MockEmbeddingProvider()
    )

    assert [table.name for table in await nlp._service.schema_manager.get_tables()] == ["items"]


def test_inspect_lists_another_schema_of_a_database_without_public(no_public: FakePostgres, caches: Path) -> None:
    result = CliRunner().invoke(
        cli, ["inspect", "--database-url", POSTGRES_URL, "--schema", "sales", "--format", "json"]
    )

    assert result.exit_code == 0, result.output
    assert [table["name"] for table in json.loads(result.stdout)] == ["orders"]
