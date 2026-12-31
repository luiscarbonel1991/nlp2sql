"""A schema that does not exist, or has no tables, against the docker PostgreSQL (#131).

Measured on 0.2.3: `nlp2sql query --schema nope` sent the provider a prompt with no
tables and exited 0, `inspect --schema nope` printed "Total tables: 0", connect() gave a
client whose ask() called the provider, and the empty table list was cached on disk.
The schema is checked where its tables are read, so a database without "public" still
works with `nlp2sql validate`, create_repository() and the MCP tool run_sql, as in 0.2.3.
The provider here is tests/fakes/fake_openai.py, which records every request.
"""

import json
import uuid
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import psycopg2
import pytest
from click.testing import CliRunner, Result
from fakes.fake_openai import FakeOpenAI
from fakes.mcp_tools import call_tools
from psycopg2 import sql

import nlp2sql
from nlp2sql import NLP2SQL, ProviderConfig, create_repository
from nlp2sql.adapters.postgres_repository import SCHEMA_CACHE_VERSION, PostgreSQLRepository
from nlp2sql.cli import cli
from nlp2sql.exceptions import QueryGenerationException, SchemaException, SchemaNotFoundException
from nlp2sql.utils.cache_files import to_json

pytestmark = pytest.mark.integration

FORMATS = ["summary", "table", "json", "csv"]


def _run(url: str, statement: sql.Composable | str, params: tuple = ()) -> None:
    conn = psycopg2.connect(url)
    conn.autocommit = True
    try:
        with conn.cursor() as cursor:
            cursor.execute(statement, params)
    finally:
        conn.close()


@pytest.fixture
def missing_schema() -> str:
    """A name no schema of the test database has."""
    return f"nlp2sql_131_missing_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def empty_schema(postgres_available: str) -> Iterator[str]:
    """A schema with no tables, created for one test (testuser is the container's superuser)."""
    name = f"nlp2sql_131_empty_{uuid.uuid4().hex[:8]}"
    _run(postgres_available, sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
    yield name
    # CASCADE: a test may have created a table in it
    _run(postgres_available, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


@pytest.fixture
def database_without_public(postgres_available: str) -> Iterator[str]:
    """URL of a database of its own without the schema public, whose schema sales_131 has a table.

    public is nlp2sql's default schema: a database whose tables are all in other schemas
    worked with validate, create_repository() and run_sql in 0.2.3. testuser is the
    container's superuser, here and in CI.
    """
    name = f"nlp2sql_131_no_public_{uuid.uuid4().hex[:8]}"
    _run(postgres_available, sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = f"{postgres_available.rsplit('/', 1)[0]}/{name}"
    try:
        _run(url, "DROP SCHEMA public CASCADE")
        _run(url, "CREATE SCHEMA sales_131")
        _run(url, "CREATE TABLE sales_131.orders (id integer PRIMARY KEY, total numeric)")
        _run(url, "INSERT INTO sales_131.orders VALUES (1, 10), (2, 20)")
        yield url
    finally:
        _run(
            postgres_available,
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (name,),
        )
        _run(postgres_available, sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def _database(url: str) -> str:
    return url.rsplit("/", 1)[1]


def _query(url: str, schema: str) -> Result:
    return CliRunner().invoke(
        cli,
        [
            "query",
            "--database-url",
            url,
            "--schema",
            schema,
            "--question",
            "How many users are there?",
            "--api-key",
            "sk-test",
            "--embedding-provider",
            "none",
        ],
    )


async def _connect(url: str, **kwargs: Any) -> NLP2SQL:  # noqa: ANN401 - connect()'s arguments
    return await nlp2sql.connect(url, provider=ProviderConfig(provider="openai", api_key="sk-test"), **kwargs)


def _written(directory: Path) -> list[Path]:
    """Everything under ``directory``, directories included."""
    return sorted(directory.rglob("*"))


def _files(directory: Path) -> list[Path]:
    # Reading the tables of a schema creates the directory of their cache first
    return [path for path in _written(directory) if path.is_file()]


def _mcp_env(url: str, base_url: str, directory: Path) -> dict[str, str]:
    return {
        "NLP2SQL_DEFAULT_DB_URL": url,
        "NLP2SQL_LLM_BASE_URL": base_url,
        "NLP2SQL_EMBEDDINGS_DIR": str(directory / "embeddings"),
        "NLP2SQL_EXAMPLES_DIR": str(directory / "examples"),
    }


# ── A schema that does not exist ───────────────────────────────────────


def test_query_names_the_schemas_that_exist_and_asks_no_provider(
    postgres_available: str, missing_schema: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    result = _query(postgres_available, missing_schema)

    assert result.exit_code == 1
    expected = f"Schema '{missing_schema}' does not exist in database '{_database(postgres_available)}'."
    assert expected in result.stderr
    available = result.stderr.split("Available schemas: ", 1)[1].strip().split(", ")
    assert "public" in available
    assert not [name for name in available if name.startswith(("pg_", "information_schema"))]
    assert result.stdout == ""
    assert fake_openai.requests == []
    # No tables cache, no schema index
    assert _written(isolated_caches) == []


@pytest.mark.parametrize("output_format", FORMATS)
def test_inspect_fails_in_every_format(
    postgres_available: str, missing_schema: str, isolated_caches: Path, output_format: str
) -> None:
    result = CliRunner().invoke(
        cli,
        ["inspect", "--database-url", postgres_available, "--schema", missing_schema, "--format", output_format],
    )

    assert result.exit_code == 1
    assert f"Schema '{missing_schema}' does not exist" in result.stderr
    assert "Available schemas: " in result.stderr
    assert result.stdout == ""
    assert _files(isolated_caches) == []


@pytest.mark.asyncio
async def test_connect_raises_before_any_provider_call(
    postgres_available: str, missing_schema: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    with pytest.raises(SchemaNotFoundException) as raised:
        await _connect(postgres_available, schema=missing_schema)

    # Caught by code that catches SchemaException, and by code written for 0.2.3
    assert isinstance(raised.value, SchemaException)
    assert isinstance(raised.value, QueryGenerationException)
    assert raised.value.details["schema"] == missing_schema
    assert "public" in raised.value.details["available_schemas"]
    assert fake_openai.requests == []
    assert _written(isolated_caches) == []


@pytest.mark.asyncio
async def test_connect_with_examples_embeds_nothing(
    postgres_available: str, missing_schema: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    examples = [{"question": "How many users?", "sql": "SELECT COUNT(*) FROM users", "database_type": "postgres"}]

    with pytest.raises(SchemaNotFoundException, match="does not exist"):
        await _connect(postgres_available, schema=missing_schema, examples=examples)

    # OpenAI chat uses OpenAI embeddings: the fake would have seen them
    assert fake_openai.requests == []
    assert _written(isolated_caches) == []


def test_an_empty_list_cached_by_an_older_release_does_not_hide_the_error(
    postgres_available: str, missing_schema: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    # What 0.2.3 left on disk after `--schema nope`
    path = PostgreSQLRepository(postgres_available, missing_schema)._get_tables_cache_path(missing_schema)
    cache = {
        "tables": [],
        "created_at": datetime.now(),
        "schema_name": missing_schema,
        "table_count": 0,
        "version": SCHEMA_CACHE_VERSION,
    }
    path.write_bytes(to_json(cache))

    # inspect reads the tables cache as it finds it: the empty list must not be read back
    result = CliRunner().invoke(
        cli, ["inspect", "--database-url", postgres_available, "--schema", missing_schema, "--format", "json"]
    )
    assert result.exit_code == 1
    assert f"Schema '{missing_schema}' does not exist" in result.stderr
    assert result.stdout == ""
    assert _files(isolated_caches) == [path]

    result = _query(postgres_available, missing_schema)

    assert result.exit_code == 1
    assert f"Schema '{missing_schema}' does not exist" in result.stderr
    assert fake_openai.requests == []
    # With no schema index, query refreshes the tables first, as 0.2.3 did: the old list is dropped
    assert _files(isolated_caches) == []


def test_mcp_tools_return_the_error(
    postgres_available: str, missing_schema: str, fake_openai: FakeOpenAI, tmp_path: Path
) -> None:
    results = call_tools(
        {
            "ask_database": ("ask_database", {"question": "How many users?", "schema": missing_schema}),
            "explore_schema": ("explore_schema", {"schema": missing_schema}),
            # As in 0.2.3: the SQL names its tables, and the schema only sets the search_path
            "run_sql": ("run_sql", {"sql": "SELECT count(*) AS n FROM public.users", "schema": missing_schema}),
            # As in 0.2.3 too: a search finds no table, and a table is not found
            "search": ("explore_schema", {"schema": missing_schema, "search": "user"}),
            "table": ("explore_schema", {"schema": missing_schema, "table": "users"}),
        },
        cwd=tmp_path,
        env=_mcp_env(postgres_available, fake_openai.base_url, tmp_path),
    )

    for tool in ("ask_database", "explore_schema"):
        assert results[tool]["error_type"] == "SchemaNotFoundException", tool
        assert f"Schema '{missing_schema}' does not exist" in results[tool]["error"], tool
        assert "Available schemas: " in results[tool]["error"], tool
    assert results["run_sql"]["row_count"] == 1
    assert results["search"]["tables"] == []
    assert results["table"]["error_type"] == "SchemaException"
    assert "not found" in results["table"]["error"]
    assert fake_openai.requests == []
    assert _files(tmp_path) == []


# ── A schema that exists and has no tables ─────────────────────────────


def test_query_refuses_a_schema_with_no_tables(
    postgres_available: str, empty_schema: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    result = _query(postgres_available, empty_schema)

    assert result.exit_code == 1
    assert f"Schema '{empty_schema}' has no tables: there is nothing to ask about" in result.stderr
    assert fake_openai.requests == []
    assert not [path for path in _files(isolated_caches) if path.name.startswith("tables_cache_")]


def test_a_table_created_after_a_refusal_is_seen_on_the_next_run(
    postgres_available: str, empty_schema: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    # The refusal is not cached: 0.2.3 cached the empty list for the whole TTL
    assert _query(postgres_available, empty_schema).exit_code == 1
    table = sql.SQL("CREATE TABLE {}.users (id integer PRIMARY KEY, name text)").format(sql.Identifier(empty_schema))
    _run(postgres_available, table)

    result = _query(postgres_available, empty_schema)

    assert result.exit_code == 0, result.output
    assert fake_openai.calls("generate") == 1


@pytest.mark.asyncio
async def test_connect_refuses_a_schema_with_no_tables(
    postgres_available: str, empty_schema: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    with pytest.raises(SchemaException, match=f"Schema '{empty_schema}' has no tables"):
        await _connect(postgres_available, schema=empty_schema)

    assert fake_openai.requests == []


@pytest.mark.parametrize("output_format", FORMATS)
def test_inspect_lists_a_schema_with_no_tables_with_a_warning(
    postgres_available: str, empty_schema: str, isolated_caches: Path, output_format: str
) -> None:
    result = CliRunner().invoke(
        cli,
        ["inspect", "--database-url", postgres_available, "--schema", empty_schema, "--format", output_format],
    )

    assert result.exit_code == 0, result.output
    assert f"[WARNING] Schema '{empty_schema}' has no tables\n" in result.stderr
    if output_format == "json":
        assert json.loads(result.stdout) == []
    if output_format == "summary":
        assert "Total tables: 0" in result.stdout


def test_mcp_lists_no_tables_and_refuses_the_question(
    postgres_available: str, empty_schema: str, fake_openai: FakeOpenAI, tmp_path: Path
) -> None:
    results = call_tools(
        {
            "ask_database": ("ask_database", {"question": "How many users?", "schema": empty_schema}),
            "explore_schema": ("explore_schema", {"schema": empty_schema}),
            "run_sql": ("run_sql", {"sql": "SELECT 1 AS one", "schema": empty_schema}),
        },
        cwd=tmp_path,
        env=_mcp_env(postgres_available, fake_openai.base_url, tmp_path),
    )

    assert results["explore_schema"]["total_tables"] == 0
    assert results["explore_schema"]["tables"] == []
    assert results["ask_database"]["error_type"] == "SchemaException"
    assert f"Schema '{empty_schema}' has no tables" in results["ask_database"]["error"]
    assert results["run_sql"]["results"] == [{"one": 1}]
    assert fake_openai.requests == []


# ── Filters that leave no table, and a schema with tables ──────────────


@pytest.mark.asyncio
async def test_connect_refuses_filters_that_leave_no_table(
    postgres_available: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    with pytest.raises(SchemaException, match=r"^No table of schema 'public' is left after the schema filters \("):
        await _connect(postgres_available, schema_filters={"include_tables": ["no_such_table"]})

    assert fake_openai.requests == []


def test_a_schema_with_tables_is_asked_about_as_before(
    postgres_available: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    result = _query(postgres_available, "public")

    assert result.exit_code == 0, result.output
    assert f"SQL: {fake_openai.sql}" in result.stdout
    assert fake_openai.calls("generate") == 1
    prompt = next(request["prompt"] for request in fake_openai.requests if request["kind"] == "generate")
    assert "Table: users" in prompt


# ── A database without the schema public ───────────────────────────────


def test_validate_works_on_a_database_without_public(database_without_public: str) -> None:
    # No provider is checked: only the database
    with patch("nlp2sql.cli.configured_providers", return_value=[]):
        result = CliRunner().invoke(cli, ["validate"], env={"DATABASE_URL": database_without_public})

    assert result.exit_code == 0, result.output
    assert "[OK] Database connection: Success" in result.output


@pytest.mark.asyncio
async def test_run_sql_runs_on_a_database_without_public(database_without_public: str) -> None:
    # What the MCP tool run_sql does with the default schema: create_repository(), then the SQL
    repository = await create_repository(database_without_public)

    result = await repository.execute_query("SELECT count(*) AS orders FROM sales_131.orders")

    assert result["results"] == [{"orders": 2}]


def test_inspect_lists_the_schema_that_exists(database_without_public: str, isolated_caches: Path) -> None:
    result = CliRunner().invoke(
        cli, ["inspect", "--database-url", database_without_public, "--schema", "sales_131", "--format", "json"]
    )

    assert result.exit_code == 0, result.output
    assert [table["name"] for table in json.loads(result.stdout)] == ["orders"]


def test_mcp_tools_on_a_database_without_public(
    database_without_public: str, fake_openai: FakeOpenAI, tmp_path: Path
) -> None:
    results = call_tools(
        {
            "run_sql": ("run_sql", {"sql": "SELECT count(*) AS orders FROM sales_131.orders"}),
            "explore sales_131": ("explore_schema", {"schema": "sales_131"}),
            "explore public": ("explore_schema", {}),
            "ask public": ("ask_database", {"question": "How many orders?"}),
        },
        cwd=tmp_path,
        env=_mcp_env(database_without_public, fake_openai.base_url, tmp_path),
    )

    assert results["run_sql"]["results"] == [{"orders": 2}]
    assert [table["name"] for table in results["explore sales_131"]["tables"]] == ["orders"]
    missing = f"Schema 'public' does not exist in database '{_database(database_without_public)}'"
    for name in ("explore public", "ask public"):
        assert results[name]["error_type"] == "SchemaNotFoundException", name
        assert results[name]["error"] == f"{missing}. Available schemas: sales_131", name
    assert fake_openai.requests == []


@pytest.mark.asyncio
async def test_connect_with_the_default_schema_fails_before_any_provider_request(
    database_without_public: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    with pytest.raises(SchemaNotFoundException) as raised:
        await _connect(database_without_public)

    assert str(raised.value) == (
        f"Schema 'public' does not exist in database '{_database(database_without_public)}'. "
        "Available schemas: sales_131"
    )
    assert fake_openai.requests == []
    assert _written(isolated_caches) == []


def test_query_with_the_default_schema_fails_before_any_provider_request(
    database_without_public: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    result = _query(database_without_public, "public")

    assert result.exit_code == 1
    assert result.stderr == (
        f"[ERROR] Application Error: Schema 'public' does not exist in database "
        f"'{_database(database_without_public)}'. Available schemas: sales_131\n"
    )
    assert fake_openai.requests == []
    assert _written(isolated_caches) == []
