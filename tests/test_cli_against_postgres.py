"""The CLI against the docker database: real row counts, and the caches connect() wrote.

Measured on 0.2.0rc17: `inspect` reported row_count 0 for every table of the docker
database (users has 8 rows) because it summed write counters since the last statistics
reset, and `cache info` found none of the files connect() had just written.

`query` sent max_tokens 1000 whatever NLP2SQL_MAX_TOKENS said (#125).
"""

import json
import re
import sys
import uuid
from collections.abc import Iterator
from urllib.parse import urlsplit

import psycopg2
import pytest
from click.testing import CliRunner, Result
from fakes.fake_gemini import FakeGemini
from fakes.fake_openai import FakeOpenAI
from psycopg2 import sql
from test_cli_generation_parameters import CASES, SetEnvironment, check_endpoint_request, check_gemini_request

import nlp2sql
from nlp2sql import ProviderConfig
from nlp2sql.cli import cli

pytestmark = pytest.mark.integration


def _row_counts(url: str, tables: list[str]) -> dict[str, int]:
    with psycopg2.connect(url) as conn, conn.cursor() as cur:
        counts = {}
        for table in tables:
            cur.execute(f"SELECT COUNT(*) FROM {table}")  # noqa: S608 — fixed table names
            counts[table] = cur.fetchone()[0]
    return counts


def _rewrite_rows_without_changing_them(url: str, table: str, times: int) -> None:
    """Add update counts to pg_stat_user_tables; the data stays the same."""
    conn = psycopg2.connect(url)
    try:
        with conn.cursor() as cur:
            for _ in range(times):
                cur.execute(f"UPDATE {table} SET id = id")  # noqa: S608 — fixed table name
            cur.execute("SELECT pg_stat_force_next_flush()")
        conn.commit()
    finally:
        conn.close()


def test_inspect_reports_rows_not_writes(postgres_available, isolated_caches):
    # Two no-op updates make the old formula (inserts + updates + deletes) differ from the
    # row count both on a freshly loaded database and on one whose statistics were reset
    _rewrite_rows_without_changing_them(postgres_available, "users", times=2)

    result = CliRunner().invoke(
        cli, ["inspect", "--database-url", postgres_available, "--format", "json", "--include-tables", "users,orders"]
    )

    assert result.exit_code == 0, result.output
    reported = {table["name"]: table["row_count"] for table in json.loads(result.stdout)}
    assert reported == _row_counts(postgres_available, ["orders", "users"])


@pytest.mark.asyncio
async def test_cache_commands_find_and_clear_what_connect_wrote(postgres_available, fake_openai, isolated_caches):
    await nlp2sql.connect(
        postgres_available,
        provider=ProviderConfig(provider="openai", api_key="sk-test"),
        examples=[{"question": "How many users?", "sql": "SELECT COUNT(*) FROM users", "database_type": "postgres"}],
    )
    written = sorted(path for path in isolated_caches.rglob("*") if path.is_file())

    info = CliRunner().invoke(cli, ["cache", "info", "--database-url", postgres_available])
    clear = CliRunner().invoke(cli, ["cache", "clear", "--all", "--database-url", postgres_available])

    assert info.exit_code == 0, info.output
    for name in ("schema_index.faiss", "schema_metadata.json", "tables_cache_public.json", "examples_metadata.json"):
        assert name in info.stdout, name
    assert clear.exit_code == 0, clear.output
    assert f"Cleared {len(written)} cache file(s)" in clear.stdout
    assert not [path for path in isolated_caches.rglob("*") if path.is_file()]


@pytest.fixture
def other_endpoint() -> Iterator[FakeOpenAI]:
    """A second OpenAI-compatible server: the one that serves the model, not OpenAI."""
    fake = FakeOpenAI().start()
    yield fake
    fake.stop()


@pytest.mark.usefixtures("isolated_caches")
def test_query_with_base_url_asks_that_endpoint_and_not_openai(
    postgres_available: str, fake_openai: FakeOpenAI, other_endpoint: FakeOpenAI, monkeypatch: pytest.MonkeyPatch
) -> None:
    # fake_openai stands in for OpenAI itself, with a key in the environment: nothing goes there
    monkeypatch.setenv("OPENAI_API_KEY", "sk-key-from-the-environment")
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)

    result = CliRunner().invoke(
        cli,
        ["query", "--database-url", postgres_available, "--question", "How many users are there?"]
        + ["--base-url", other_endpoint.base_url, "--model", "llama3.2"],  # noqa: RUF005 (one option per line)
    )

    request = other_endpoint.requests[-1]
    assert result.exit_code == 0, result.output
    assert other_endpoint.sql in result.stdout
    assert request["body"]["model"] == "llama3.2"
    assert "sk-key-from-the-environment" not in request["authorization"]
    assert fake_openai.requests == []


@pytest.mark.parametrize("case", CASES)
def test_query_asks_gemini_for_the_budget_of_the_options_or_the_variables(
    postgres_available: str, fake_gemini: FakeGemini, generation_environment: SetEnvironment, case: str
) -> None:
    """2000 without options, NLP2SQL_MAX_TOKENS when it is set, and --max-tokens over both (#125)."""
    check_gemini_request(postgres_available, fake_gemini, generation_environment, case)


@pytest.mark.parametrize("case", CASES)
def test_query_asks_an_endpoint_with_the_options_or_the_variables(
    postgres_available: str, other_endpoint: FakeOpenAI, generation_environment: SetEnvironment, case: str
) -> None:
    """max_tokens and temperature as for Gemini, with NLP2SQL_TEMPERATURE and --temperature (#125)."""
    check_endpoint_request(postgres_available, other_endpoint, generation_environment, case)


# What `nlp2sql setup` prints for the user to complete (#130)
EXPORT_LINE = re.compile(r"^   export DATABASE_URL='(\S+)'$", re.MULTILINE)
SETUP_HINT = "Hint: Percent-encode these characters in the password:\n"
# "   @ as %40, / as %2F, ..." under the hint
HINT_ENCODING = re.compile(r"(\S) as (%[0-9A-F]{2})")
# Every character the setup hint says to encode, and : $ ! that need no encoding
SETUP_ROLE_PASSWORD = "p@ss/w?rd#50%[x]'q:y$!"  # noqa: S105 (the test value)


@pytest.fixture
def role_named_with_an_at_sign(postgres_available: str) -> Iterator[str]:
    """A login role whose name holds an @ and whose password holds SETUP_ROLE_PASSWORD."""
    role = f"ana@nlp2sql-130-{uuid.uuid4().hex[:8]}"
    conn = psycopg2.connect(postgres_available)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            create = sql.SQL("CREATE ROLE {} LOGIN PASSWORD %s").format(sql.Identifier(role))
            cur.execute(create, (SETUP_ROLE_PASSWORD,))
        yield role
    finally:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
        conn.close()


def _validate(monkeypatch: pytest.MonkeyPatch, database_url: str) -> Result:
    """`nlp2sql validate` with DATABASE_URL set and no provider key, so no provider is called."""
    for variable in ProviderConfig.API_KEY_ENV_VARS.values():
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("DATABASE_URL", database_url)
    return CliRunner().invoke(cli, ["validate"])


@pytest.mark.usefixtures("isolated_caches")
def test_the_url_setup_prints_signs_in_once_the_password_is_put_in(
    postgres_available: str, role_named_with_an_at_sign: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = urlsplit(postgres_available)
    # setup offers the database step only when a provider key is set; the key test is declined
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    answers = f"n\ny\npostgresql\n{server.hostname}\n{server.port}\n{role_named_with_an_at_sign}\n{server.path[1:]}\n"
    setup = CliRunner().invoke(cli, ["setup"], input=answers)
    assert setup.exit_code == 0, setup.output
    printed_url = EXPORT_LINE.search(setup.output).group(1)
    # The password encoded as the hint says: only the characters it lists
    encodings = dict(HINT_ENCODING.findall(setup.output.split(SETUP_HINT, 1)[1].splitlines()[0]))
    assert set(SETUP_ROLE_PASSWORD) >= set(encodings), encodings
    encoded = "".join(encodings.get(character, character) for character in SETUP_ROLE_PASSWORD)

    signed_in = _validate(monkeypatch, printed_url.replace("<password>", encoded))
    # The server checks the password: the same URL with another one is refused
    refused = _validate(monkeypatch, printed_url.replace("<password>", "not-the-password"))

    assert signed_in.exit_code == 0, signed_in.output
    assert "[OK] Database connection: Success" in signed_in.output
    assert refused.exit_code == 1, refused.output
    assert "[ERROR] Database connection" in refused.output
