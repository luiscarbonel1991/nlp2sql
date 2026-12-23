"""The CLI against MySQL and MariaDB: what `query` asks with (#125), and the caches connect() wrote.

`query` sent max_tokens 1000 whatever NLP2SQL_MAX_TOKENS said. The same checks run against
PostgreSQL in `test_cli_against_postgres.py`; the cases are in `test_cli_generation_parameters.py`.

`cache info` and `cache clear` with `--database-url` missed the table list: the repository
names it after the database of the URL, and they looked for `tables_cache_public.pkl`.
"""

from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from click.testing import CliRunner
from fakes.fake_gemini import FakeGemini
from fakes.fake_openai import FakeOpenAI
from test_cli_generation_parameters import CASES, SetEnvironment, check_endpoint_request, check_gemini_request

import nlp2sql
from nlp2sql import ProviderConfig
from nlp2sql.cli import cli

pytest.importorskip("pymysql")

pytestmark = pytest.mark.integration


@pytest.fixture
def endpoint() -> Iterator[FakeOpenAI]:
    """An OpenAI-compatible server that serves an open model."""
    fake = FakeOpenAI().start()
    yield fake
    fake.stop()


@pytest.mark.parametrize("case", CASES)
def test_query_asks_gemini_for_the_budget_of_the_options_or_the_variables(
    mysql_available: str, fake_gemini: FakeGemini, generation_environment: SetEnvironment, case: str
) -> None:
    """2000 without options, NLP2SQL_MAX_TOKENS when it is set, and --max-tokens over both."""
    check_gemini_request(mysql_available, fake_gemini, generation_environment, case)


@pytest.mark.parametrize("case", CASES)
def test_query_asks_an_endpoint_with_the_options_or_the_variables(
    mysql_available: str, endpoint: FakeOpenAI, generation_environment: SetEnvironment, case: str
) -> None:
    """max_tokens and temperature as for Gemini, with NLP2SQL_TEMPERATURE and --temperature."""
    check_endpoint_request(mysql_available, endpoint, generation_environment, case)


@pytest.mark.asyncio
@pytest.mark.parametrize("cache_by_name", [False, True], ids=["cache_default", "cache_by_name"])
@pytest.mark.parametrize("connect_with", ["default", "name", "empty"], ids="connect_{}".format)
async def test_cache_commands_find_and_clear_what_connect_wrote(
    mysql_available: str, fake_openai: FakeOpenAI, isolated_caches: Path, connect_with: str, cache_by_name: bool
) -> None:
    """Whether connect() and the cache command name the database of the URL or leave it out."""
    database = urlsplit(mysql_available).path.lstrip("/")
    schema = {"default": {}, "name": {"schema": database}, "empty": {"schema": ""}}[connect_with]
    await nlp2sql.connect(
        mysql_available,
        provider=ProviderConfig(provider="openai", api_key="sk-test"),
        examples=[{"question": "How many users?", "sql": "SELECT COUNT(*) FROM users", "database_type": "mysql"}],
        **schema,
    )
    written = sorted(path for path in isolated_caches.rglob("*") if path.is_file())
    one_database = ["--database-url", mysql_available, *(["--schema", database] if cache_by_name else [])]

    info = CliRunner().invoke(cli, ["cache", "info", *one_database])
    clear = CliRunner().invoke(cli, ["cache", "clear", "--all", *one_database])

    assert info.exit_code == 0, info.output
    for name in ("schema_index.faiss", "schema_metadata.pkl", f"tables_cache_{database}.pkl", "examples_index.faiss"):
        assert name in info.stdout, name
    assert clear.exit_code == 0, clear.output
    assert f"Cleared {len(written)} cache file(s)" in clear.stdout
    assert not [path for path in isolated_caches.rglob("*") if path.is_file()]
