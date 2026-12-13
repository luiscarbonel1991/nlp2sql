"""A schema that does not exist, or has no tables, against MySQL and MariaDB (#131).

In MySQL a schema is a database: `--schema` names another database of the server, and
every connection opens it. A missing one failed on 0.2.3 with the server's own error and
no list of the databases there are. The server answers 1049 (unknown database) to a user
with privileges on every database, and 1044 (access denied to the database) to a user,
like testuser, with privileges on some: it does not tell such a user whether a database
it may not use exists. The provider is tests/fakes/fake_openai.py.
"""

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from click.testing import CliRunner, Result
from conftest import MYSQL_ROOT_PASS, MYSQL_ROOT_USER, MYSQL_USER, require_integration
from fakes.fake_openai import FakeOpenAI
from fakes.mcp_tools import call_tools

import nlp2sql
from nlp2sql import NLP2SQL, ProviderConfig
from nlp2sql.cli import cli
from nlp2sql.exceptions import QueryGenerationException, SchemaException, SchemaNotFoundException

pytestmark = pytest.mark.integration

FORMATS = ["summary", "table", "json", "csv"]
SYSTEM_DATABASES = {"information_schema", "mysql", "performance_schema", "sys"}


@pytest.fixture
def missing_schema() -> str:
    """A name no database of the server has."""
    return f"nlp2sql_131_missing_{uuid.uuid4().hex[:8]}"


def _root_url(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{MYSQL_ROOT_USER}:{MYSQL_ROOT_PASS}@{parts.hostname}:{parts.port}{parts.path}"


def _as_root(url: str, *statements: str) -> None:
    import pymysql

    parts = urlsplit(url)
    try:
        conn = pymysql.connect(
            host=parts.hostname, port=parts.port, user=MYSQL_ROOT_USER, password=MYSQL_ROOT_PASS, connect_timeout=3
        )
    except pymysql.MySQLError as error:
        message = f"cannot sign in as {MYSQL_ROOT_USER} (NLP2SQL_TEST_MYSQL_ROOT_USER/_PASS): {error.args}"
        if require_integration():
            pytest.fail(f"{message} (NLP2SQL_REQUIRE_INTEGRATION set — refusing to skip)")
        pytest.skip(message)
    try:
        with conn.cursor() as cursor:
            for statement in statements:
                cursor.execute(statement)
    finally:
        conn.close()


@pytest.fixture
def empty_database(mysql_available: str) -> Iterator[str]:
    """A database with no tables that testuser may use, created for one test as root."""
    name = f"nlp2sql_131_empty_{uuid.uuid4().hex[:8]}"
    grantee = f"'{MYSQL_USER}'@'%'"
    _as_root(
        mysql_available,
        f"CREATE DATABASE `{name}`",
        f"GRANT ALL PRIVILEGES ON `{name}`.* TO {grantee}",
    )
    yield name
    # The database first, so that it goes even if the grant cannot be revoked. Removing
    # a database leaves its grants behind
    _as_root(mysql_available, f"DROP DATABASE `{name}`", f"REVOKE ALL PRIVILEGES ON `{name}`.* FROM {grantee}")


def _query(url: str, *args: str) -> Result:
    return CliRunner().invoke(
        cli,
        [
            "query",
            "--database-url",
            url,
            "--question",
            "How many users are there?",
            "--api-key",
            "sk-test",
            "--embedding-provider",
            "none",
            *args,
        ],
    )


async def _connect(url: str, **kwargs: Any) -> NLP2SQL:  # noqa: ANN401 - connect()'s arguments
    return await nlp2sql.connect(url, provider=ProviderConfig(provider="openai", api_key="sk-test"), **kwargs)


def _available(message: str) -> list[str]:
    return message.split("Available schemas: ", 1)[1].strip().split(", ")


def _files(directory: Path) -> list[Path]:
    return sorted(directory.rglob("*"))


def _mcp_env(url: str, base_url: str, directory: Path) -> dict[str, str]:
    return {
        "NLP2SQL_DEFAULT_DB_URL": url,
        "NLP2SQL_LLM_BASE_URL": base_url,
        "NLP2SQL_EMBEDDINGS_DIR": str(directory / "embeddings"),
        "NLP2SQL_EXAMPLES_DIR": str(directory / "examples"),
    }


# ── A database that does not exist ─────────────────────────────────────


def test_query_names_the_databases_the_user_can_use_and_asks_no_provider(
    mysql_available: str, missing_schema: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    result = _query(mysql_available, "--schema", missing_schema)

    assert result.exit_code == 1
    assert (
        f"Schema '{missing_schema}' does not exist, or user '{MYSQL_USER}' has no access to it "
        "(in MySQL and MariaDB a schema is a database). Available schemas: "
    ) in result.stderr
    available = _available(result.stderr)
    assert "testdb" in available
    assert not SYSTEM_DATABASES & set(available)
    assert result.stdout == ""
    assert fake_openai.requests == []
    assert _files(isolated_caches) == []


@pytest.mark.asyncio
async def test_a_user_with_every_privilege_is_told_it_does_not_exist(
    mysql_available: str, missing_schema: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    # Root gets 1049, unknown database, and sees every database. Skips (fails in CI) as
    # the fixtures do when root cannot sign in
    _as_root(mysql_available)
    with pytest.raises(SchemaNotFoundException) as raised:
        await _connect(_root_url(mysql_available), schema=missing_schema)

    message = str(raised.value)
    assert message.startswith(f"Schema '{missing_schema}' does not exist on this server (in MySQL and MariaDB")
    assert "testdb" in _available(message)
    assert not SYSTEM_DATABASES & set(_available(message))
    assert fake_openai.requests == []
    assert _files(isolated_caches) == []


@pytest.mark.parametrize("output_format", FORMATS)
def test_inspect_fails_in_every_format(
    mysql_available: str, missing_schema: str, isolated_caches: Path, output_format: str
) -> None:
    result = CliRunner().invoke(
        cli, ["inspect", "--database-url", mysql_available, "--schema", missing_schema, "--format", output_format]
    )

    assert result.exit_code == 1
    assert f"Schema '{missing_schema}' does not exist" in result.stderr
    assert "testdb" in _available(result.stderr)
    assert result.stdout == ""
    assert _files(isolated_caches) == []


@pytest.mark.asyncio
async def test_connect_raises_before_any_provider_call(
    mysql_available: str, missing_schema: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    with pytest.raises(SchemaNotFoundException) as raised:
        await _connect(mysql_available, schema=missing_schema)

    # Caught by code that catches SchemaException, and by code written for 0.2.3
    assert isinstance(raised.value, SchemaException)
    assert isinstance(raised.value, QueryGenerationException)
    assert raised.value.details["schema"] == missing_schema
    assert "testdb" in raised.value.details["available_schemas"]
    assert fake_openai.requests == []
    assert _files(isolated_caches) == []


@pytest.mark.asyncio
async def test_a_url_whose_database_does_not_exist_gets_the_same_error(
    mysql_available: str, missing_schema: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    url = mysql_available.rsplit("/", 1)[0] + f"/{missing_schema}"

    # 0.2.3 raised QueryGenerationException ("Service initialization failed: ...") here
    with pytest.raises(QueryGenerationException, match=f"^Schema '{missing_schema}' does not exist") as raised:
        await _connect(url)

    assert isinstance(raised.value, SchemaNotFoundException)

    assert fake_openai.requests == []


def test_mcp_tools_return_the_error(
    mysql_available: str, missing_schema: str, fake_openai: FakeOpenAI, tmp_path: Path
) -> None:
    results = call_tools(
        {
            "ask_database": ("ask_database", {"question": "How many users?", "schema": missing_schema}),
            "explore_schema": ("explore_schema", {"schema": missing_schema}),
            "run_sql": ("run_sql", {"sql": "SELECT 1", "schema": missing_schema}),
            "search": ("explore_schema", {"schema": missing_schema, "search": "user"}),
        },
        cwd=tmp_path,
        env=_mcp_env(mysql_available, fake_openai.base_url, tmp_path),
    )

    # Every connection names the database, so run_sql and a search fail too, as in 0.2.3
    for tool in ("ask_database", "explore_schema", "run_sql", "search"):
        assert results[tool]["error_type"] == "SchemaNotFoundException", tool
        assert f"Schema '{missing_schema}' does not exist" in results[tool]["error"], tool
        assert "testdb" in _available(results[tool]["error"]), tool
    assert fake_openai.requests == []
    assert _files(tmp_path) == []


# ── A database that exists and has no tables ───────────────────────────


def test_query_refuses_a_database_with_no_tables(
    mysql_available: str, empty_database: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    result = _query(mysql_available, "--schema", empty_database)

    assert result.exit_code == 1
    assert f"Schema '{empty_database}' has no tables: there is nothing to ask about" in result.stderr
    assert fake_openai.requests == []
    assert not [path for path in _files(isolated_caches) if path.name.startswith("tables_cache_")]


def test_a_table_created_after_a_refusal_is_seen_on_the_next_run(
    mysql_available: str, empty_database: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    import pymysql

    # The refusal is not cached: 0.2.3 cached the empty list for the whole TTL
    assert _query(mysql_available, "--schema", empty_database).exit_code == 1
    parts = urlsplit(mysql_available)
    conn = pymysql.connect(
        host=parts.hostname, port=parts.port, user=parts.username, password=parts.password, database=empty_database
    )
    try:
        with conn.cursor() as cursor:
            cursor.execute("CREATE TABLE users (id INT PRIMARY KEY, name VARCHAR(50))")
    finally:
        conn.close()

    result = _query(mysql_available, "--schema", empty_database)

    assert result.exit_code == 0, result.output
    assert fake_openai.calls("generate") == 1


@pytest.mark.asyncio
async def test_connect_refuses_a_database_with_no_tables(
    mysql_available: str, empty_database: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    with pytest.raises(SchemaException, match=f"Schema '{empty_database}' has no tables"):
        await _connect(mysql_available, schema=empty_database)

    assert fake_openai.requests == []


@pytest.mark.parametrize("output_format", FORMATS)
def test_inspect_lists_a_database_with_no_tables_with_a_warning(
    mysql_available: str, empty_database: str, isolated_caches: Path, output_format: str
) -> None:
    result = CliRunner().invoke(
        cli, ["inspect", "--database-url", mysql_available, "--schema", empty_database, "--format", output_format]
    )

    assert result.exit_code == 0, result.output
    assert f"[WARNING] Schema '{empty_database}' has no tables\n" in result.stderr
    if output_format == "json":
        assert json.loads(result.stdout) == []
    if output_format == "summary":
        assert "Total tables: 0" in result.stdout


def test_mcp_lists_no_tables_and_refuses_the_question(
    mysql_available: str, empty_database: str, fake_openai: FakeOpenAI, tmp_path: Path
) -> None:
    results = call_tools(
        {
            "ask_database": ("ask_database", {"question": "How many users?", "schema": empty_database}),
            "explore_schema": ("explore_schema", {"schema": empty_database}),
        },
        cwd=tmp_path,
        env=_mcp_env(mysql_available, fake_openai.base_url, tmp_path),
    )

    assert results["explore_schema"]["schema"] == empty_database
    assert results["explore_schema"]["tables"] == []
    assert results["ask_database"]["error_type"] == "SchemaException"
    assert f"Schema '{empty_database}' has no tables" in results["ask_database"]["error"]
    assert fake_openai.requests == []


# ── A database with tables ─────────────────────────────────────────────


def test_the_database_of_the_url_is_asked_about_as_before(
    mysql_available: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    result = _query(mysql_available)

    assert result.exit_code == 0, result.output
    assert f"SQL: {fake_openai.sql}" in result.stdout
    assert fake_openai.calls("generate") == 1
    prompt = next(request["prompt"] for request in fake_openai.requests if request["kind"] == "generate")
    assert "Table: users" in prompt
