"""An answer with no SQL is not a query (#127).

The three adapters read ``"sql": null`` as no SQL, as they read ``""``; 0.2.4 passed the
None on, and the column check crashed with "'NoneType' object has no attribute 'replace'".
The MCP tool ``ask_database`` executed whatever ``sql`` held, so an empty answer came back
with ``"execution_error": "Query rejected: ..."``. Now it executes nothing and returns the
model's reason. The Anthropic adapter joined a ``--`` comment line and the indented line
after it into one line, so the SQL read as part of the comment; it keeps the line break
now. The real SDKs talk to the local fake APIs of ``tests/fakes``.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fakes.fake_anthropic import FakeAnthropic
from fakes.fake_gemini import FakeGemini
from fakes.fake_openai import FakeOpenAI
from fakes.mcp_tools import call_tools

from nlp2sql.adapters._provider_errors import FORMAT_RETRY_ATTEMPTS
from nlp2sql.adapters.anthropic_adapter import AnthropicAdapter
from nlp2sql.adapters.gemini_adapter import GeminiAdapter
from nlp2sql.adapters.openai_adapter import OpenAIAdapter
from nlp2sql.core.sql_safety import has_statement, is_safe_query
from nlp2sql.exceptions import ProviderResponseFormatError
from nlp2sql.ports.ai_provider import QueryContext

SCHEMA = "Table: users\nColumns:\n  - id integer NOT NULL"
QUESTION = "What was the weather in Madrid yesterday?"
REASON = "The schema has no weather data."
NO_SQL_KEY = json.dumps({"explanation": REASON, "confidence": 0.0})
MISSING_SQL = "Response missing required 'sql' field"
# Never reached: psycopg2.connect is the fake's, and port 1 refuses a connection
DATABASE_URL = "postgresql://reader:s3cret@127.0.0.1:1/shop"


def _context() -> QueryContext:
    return QueryContext(question=QUESTION, database_type="postgres", schema_context=SCHEMA, examples=[])


# ── Adapters: "sql": null ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_openai_reads_null_sql_as_no_sql(fake_openai: FakeOpenAI) -> None:
    fake_openai.sql = None
    adapter = OpenAIAdapter(api_key="test-key")

    response = await adapter.generate_query(_context())

    assert response.sql == ""
    assert fake_openai.calls("generate") == 1


@pytest.mark.asyncio
async def test_anthropic_reads_null_sql_as_no_sql(fake_anthropic: FakeAnthropic) -> None:
    fake_anthropic.sql = None
    adapter = AnthropicAdapter(api_key="test-key")
    adapter.client = adapter.client.with_options(max_retries=0)

    response = await adapter.generate_query(_context())

    assert response.sql == ""
    assert fake_anthropic.calls("generate") == 1


@pytest.mark.asyncio
async def test_gemini_reads_null_sql_as_no_sql(fake_gemini: FakeGemini) -> None:
    fake_gemini.sql = None
    adapter = GeminiAdapter(api_key="test-key")

    response = await adapter.generate_query(_context())

    assert response.sql == ""
    assert fake_gemini.calls("generate") == 1


# ── Adapters: a missing "sql" key is still a format error ──────────────────


@pytest.mark.asyncio
async def test_openai_without_the_sql_key_is_a_format_error(fake_openai: FakeOpenAI) -> None:
    fake_openai.chat_contents = [NO_SQL_KEY] * FORMAT_RETRY_ATTEMPTS
    adapter = OpenAIAdapter(api_key="test-key")

    with pytest.raises(ProviderResponseFormatError, match=MISSING_SQL):
        await adapter.generate_query(_context())

    assert fake_openai.calls("generate") == FORMAT_RETRY_ATTEMPTS


@pytest.mark.asyncio
async def test_anthropic_without_the_sql_key_is_a_format_error() -> None:
    message = SimpleNamespace(
        content=[SimpleNamespace(type="text", text=NO_SQL_KEY, citations=None)],
        stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=10, output_tokens=5),
    )
    adapter = AnthropicAdapter(api_key="test-key")
    adapter.client.messages.create = MagicMock(side_effect=[message] * FORMAT_RETRY_ATTEMPTS)

    with pytest.raises(ProviderResponseFormatError, match=MISSING_SQL):
        await adapter.generate_query(_context())

    assert adapter.client.messages.create.call_count == FORMAT_RETRY_ATTEMPTS


@pytest.mark.asyncio
async def test_gemini_without_the_sql_key_is_a_format_error(fake_gemini: FakeGemini) -> None:
    fake_gemini.contents = [NO_SQL_KEY] * FORMAT_RETRY_ATTEMPTS
    adapter = GeminiAdapter(api_key="test-key")

    with pytest.raises(ProviderResponseFormatError, match=MISSING_SQL):
        await adapter.generate_query(_context())

    assert fake_gemini.calls("generate") == FORMAT_RETRY_ATTEMPTS


# ── Anthropic: a comment line, then the SQL ────────────────────────────────


@pytest.mark.asyncio
async def test_anthropic_keeps_the_line_break_after_a_comment_line(fake_anthropic: FakeAnthropic) -> None:
    # The JSON holds an escaped \n and then the indentation of the next line. 0.2.4 put a
    # space in place of both, so the comment ran to the end and the answer had no SQL
    fake_anthropic.sql = "-- Users per region\n    SELECT region, COUNT(*) FROM users GROUP BY region"
    adapter = AnthropicAdapter(api_key="test-key")
    adapter.client = adapter.client.with_options(max_retries=0)

    response = await adapter.generate_query(_context())

    assert response.sql == "-- Users per region\nSELECT region, COUNT(*) FROM users GROUP BY region"
    assert has_statement(response.sql) is True
    assert is_safe_query(response.sql) == (True, "")


# ── MCP: ask_database ──────────────────────────────────────────────────────

# In the server's process: an in-memory PostgreSQL, no local embeddings, and an
# execute_query that reports being called instead of running anything
SETUP = """
import sys
sys.modules["sentence_transformers"] = None
from fakes.fake_postgres import FakePostgres
FakePostgres(tables={"public": ["users"]}).install()
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository

async def execute_query(self, sql, limit=100, timeout_seconds=30):
    raise AssertionError(f"executed: {sql!r}")

PostgreSQLRepository.execute_query = execute_query
"""


def test_ask_database_does_not_execute_an_answer_with_no_sql(fake_openai: FakeOpenAI, tmp_path: Path) -> None:
    answer = json.dumps({"sql": "", "explanation": REASON, "confidence": 0.0})
    fake_openai.chat_contents = [answer, answer]

    results = call_tools(
        {
            "ask": ("ask_database", {"question": QUESTION}),
            "ask and execute": ("ask_database", {"question": QUESTION, "execute": True}),
        },
        cwd=tmp_path,
        env={
            "NLP2SQL_DEFAULT_DB_URL": DATABASE_URL,
            "NLP2SQL_LLM_BASE_URL": fake_openai.base_url,
            "NLP2SQL_EMBEDDINGS_DIR": str(tmp_path / "embeddings"),
            "NLP2SQL_EXAMPLES_DIR": str(tmp_path / "examples"),
        },
        setup=SETUP,
    )

    for name, result in results.items():
        assert result["sql"] == "", (name, result)
        assert result["no_query_reason"] == REASON, (name, result)
        assert "execution_error" not in result, (name, result)
        assert "results" not in result, (name, result)
    assert fake_openai.calls("generate") == len(results)
    assert fake_openai.calls("validate") == 0
