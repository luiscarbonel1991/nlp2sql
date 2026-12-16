"""``explain()`` is sent the system prompt without the read-only rule; questions keep it.

The OpenAI, Anthropic and Gemini adapters end the system prompt of a question with
READ_ONLY_RULE (#158). ``explain()``, and the MCP tool ``explain_sql``, which both call
``QueryGenerationService.explain_query``, send "Explain this SQL query: <sql>" through the
same ``generate_query``, so the rule reached them too. In live runs with it, Gemini
explained a DELETE as an EXPLAIN of that DELETE, OpenAI and Anthropic added that nlp2sql
will not run it, and Anthropic opened the explanation of a SELECT with "This is a request
to explain an existing query, not to execute a new one". ``explain_query`` now marks its
``QueryContext`` with ``metadata[EXPLAIN_SQL]``, and the adapters leave the rule out of
that request only. The user prompt of ``explain()`` and both prompts of a question are
unchanged. The real SDKs talk to the local fake APIs of ``tests/fakes``.
"""

from pathlib import Path
from typing import NamedTuple
from unittest.mock import AsyncMock, MagicMock

import pytest
from fakes.fake_anthropic import FakeAnthropic
from fakes.fake_gemini import FakeGemini
from fakes.fake_openai import FakeOpenAI
from fakes.mcp_tools import call_tools

from nlp2sql import ProviderConfig, create_ai_provider
from nlp2sql.adapters.anthropic_adapter import AnthropicAdapter
from nlp2sql.adapters.gemini_adapter import GeminiAdapter
from nlp2sql.adapters.openai_adapter import OpenAIAdapter
from nlp2sql.client import NLP2SQL
from nlp2sql.core.database_prompts import EXPLAIN_SQL, READ_ONLY_RULE, get_database_hint, gets_read_only_rule
from nlp2sql.core.entities import DatabaseType
from nlp2sql.ports.ai_provider import AIProviderPort, QueryContext
from nlp2sql.services.query_service import QueryGenerationService

ADAPTERS = [OpenAIAdapter, AnthropicAdapter, GeminiAdapter]
DATABASE_TYPES = ["postgres", "mysql", "redshift", "sqlite", "mssql", "oracle", "unknown_db"]

# The statement of the live runs that Gemini explained as an EXPLAIN
DELETE = "DELETE FROM orders WHERE status = 'cancelled'"
QUESTION = "How many orders were cancelled?"
SCHEMA_CONTEXT = "Table: orders\nColumns:\n  - order_id integer NOT NULL\n  - status text NULL"
# The user prompt of explain(), as the three adapters built it before and after the fix
EXPLAIN_PROMPT = (
    "Database Type: postgres\n"
    f"Question: Explain this SQL query: {DELETE}\n"
    f"Database Schema:\n{SCHEMA_CONTEXT}\n"
    "Instructions:\n"
    "1. Generate a postgres SQL query that answers the question\n"
    "2. Use EXACT column names as listed in the schema above. NEVER abbreviate, shorten, or infer column names. "
    "If a column is not explicitly listed in the schema, DO NOT use it.\n"
    "3. Follow SQL best practices and optimize for performance\n"
    "4. Include appropriate JOINs, WHERE clauses, and ORDER BY if needed\n"
    "5. Return the response in JSON format with 'sql', 'explanation', and 'confidence' fields"
)

Fake = FakeOpenAI | FakeAnthropic | FakeGemini


class Provider(NamedTuple):
    name: str
    fake: Fake


@pytest.fixture(params=["openai", "anthropic", "gemini"])
def provider(request: pytest.FixtureRequest) -> Provider:
    """A provider name and the fake API its SDK talks to."""
    return Provider(request.param, request.getfixturevalue(f"fake_{request.param}"))


def _client(provider: AIProviderPort) -> NLP2SQL:
    """What ``connect()`` builds, without the database."""
    service = QueryGenerationService(ai_provider=provider, schema_repository=MagicMock())
    service.schema_manager = MagicMock()
    service.schema_manager.find_relevant_tables = AsyncMock(return_value=[("orders", 0.9)])
    service.schema_manager.get_optimal_schema_context = AsyncMock(return_value=SCHEMA_CONTEXT)
    service._validate_column_names = AsyncMock(return_value=[])
    return NLP2SQL(service=service, database_type=DatabaseType.POSTGRES)


def _adapter(name: str) -> AIProviderPort:
    """The adapter that ``connect(provider=ProviderConfig(...))`` builds."""
    adapter = create_ai_provider(ProviderConfig(provider=name, api_key="test-key"))
    if name == "anthropic":
        adapter.client = adapter.client.with_options(max_retries=0)
    return adapter


def _sent(provider: Provider) -> list[tuple[str, str]]:
    """The system prompt and the user prompt of each generation request, in order."""
    sent = []
    for request in provider.fake.requests:
        if request["kind"] != "generate":
            continue
        body = request["body"]
        if provider.name == "anthropic":
            sent.append((body["system"], body["messages"][0]["content"]))
        elif provider.name == "gemini":
            sent.append(("".join(part["text"] for part in body["systemInstruction"]["parts"]), request["prompt"]))
        else:
            system = next(message["content"] for message in body["messages"] if message["role"] == "system")
            sent.append((system, request["prompt"]))
    return sent


# ── Through the real SDKs ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_explain_is_sent_without_the_rule(provider: Provider) -> None:
    result = await _client(_adapter(provider.name)).explain(DELETE)

    assert result["explanation"]
    ((system_prompt, prompt),) = _sent(provider)
    assert READ_ONLY_RULE not in system_prompt
    assert "read-only" not in system_prompt
    # The rest of the system prompt is still there, the dialect hint last
    assert system_prompt.startswith("You are an expert SQL query generator")
    assert system_prompt.endswith(get_database_hint("postgres"))
    assert prompt == EXPLAIN_PROMPT


@pytest.mark.asyncio
async def test_a_question_keeps_the_rule(provider: Provider) -> None:
    client = _client(_adapter(provider.name))

    await client.explain(DELETE)
    await client.ask(QUESTION)

    (explain_system, _), (question_system, question_prompt) = _sent(provider)
    assert question_system.endswith(f"\n\n{READ_ONLY_RULE}")
    assert question_system.count(READ_ONLY_RULE) == 1
    # The only difference between the two system prompts is the rule
    assert question_system == f"{explain_system}\n\n{READ_ONLY_RULE}"
    assert f"Question: {QUESTION}\n" in question_prompt


# ── The system prompt ──────────────────────────────────────────────────────


@pytest.mark.parametrize("database_type", DATABASE_TYPES)
@pytest.mark.parametrize("adapter_class", ADAPTERS)
def test_the_system_prompt_of_explain_is_that_of_a_question_without_the_rule(
    adapter_class: type[AIProviderPort], database_type: str
) -> None:
    adapter = adapter_class(api_key="test-key")

    question = adapter._get_system_prompt(database_type)
    explain = adapter._get_system_prompt(database_type, read_only_rule=False)

    assert question == f"{explain}\n\n{READ_ONLY_RULE}"
    assert READ_ONLY_RULE not in explain
    assert get_database_hint(database_type) in explain


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_class", ADAPTERS)
async def test_the_token_count_of_explain_leaves_the_rule_out(adapter_class: type[AIProviderPort]) -> None:
    """``_validate_token_count`` counts the system prompt that is sent."""
    adapter = adapter_class(api_key="test-key")
    counted: list[str] = []
    adapter.get_token_count = lambda text: counted.append(text) or 0

    for metadata in (None, {EXPLAIN_SQL: True}):
        context = QueryContext(
            question=QUESTION, database_type="postgres", schema_context=SCHEMA_CONTEXT, examples=[], metadata=metadata
        )
        await adapter._validate_token_count(context)

    system_prompts = [text for text in counted if text.startswith("You are an expert SQL query generator")]
    assert system_prompts == [
        adapter._get_system_prompt("postgres"),
        adapter._get_system_prompt("postgres", read_only_rule=False),
    ]


def test_only_the_explain_key_leaves_the_rule_out() -> None:
    assert gets_read_only_rule(None) is True
    assert gets_read_only_rule({}) is True
    # The metadata of a question, its column retry and its repairs
    assert gets_read_only_rule({"intent_context": {"intent": "select"}, "_column_retry": True}) is True
    assert gets_read_only_rule({EXPLAIN_SQL: False}) is True
    assert gets_read_only_rule({EXPLAIN_SQL: True}) is False


# ── What a provider receives ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_explain_marks_its_context_and_a_question_does_not(mock_ai_provider: AIProviderPort) -> None:
    mock_ai_provider.generate_query = AsyncMock(wraps=mock_ai_provider.generate_query)
    client = _client(mock_ai_provider)

    await client.explain(DELETE)
    await client.ask(QUESTION)

    explain, question = (call.args[0] for call in mock_ai_provider.generate_query.await_args_list)
    assert explain.metadata == {EXPLAIN_SQL: True}
    assert explain.question == f"Explain this SQL query: {DELETE}"
    assert explain.examples == []
    assert EXPLAIN_SQL not in (question.metadata or {})


# ── MCP: explain_sql ───────────────────────────────────────────────────────

# In the server's process: an in-memory PostgreSQL and no local embeddings
SETUP = """
import sys
sys.modules["sentence_transformers"] = None
from fakes.fake_postgres import FakePostgres
FakePostgres(tables={"public": ["orders"]}).install()
"""


def test_explain_sql_is_sent_without_the_rule_and_ask_database_with_it(fake_openai: FakeOpenAI, tmp_path: Path) -> None:
    results = call_tools(
        {
            "explain": ("explain_sql", {"sql": DELETE}),
            "ask": ("ask_database", {"question": QUESTION}),
        },
        cwd=tmp_path,
        env={
            # Never reached: psycopg2.connect is the fake's, and port 1 refuses a connection
            "NLP2SQL_DEFAULT_DB_URL": "postgresql://reader:s3cret@127.0.0.1:1/shop",
            "NLP2SQL_LLM_BASE_URL": fake_openai.base_url,
            "NLP2SQL_EMBEDDINGS_DIR": str(tmp_path / "embeddings"),
            "NLP2SQL_EXAMPLES_DIR": str(tmp_path / "examples"),
        },
        setup=SETUP,
    )

    assert results["explain"]["sql"] == DELETE, results["explain"]
    assert results["explain"]["explanation"], results["explain"]
    assert "error" not in results["ask"], results["ask"]
    (explain_system, explain_prompt), (question_system, _) = _sent(Provider("openai", fake_openai))
    assert f"Question: Explain this SQL query: {DELETE}\n" in explain_prompt
    assert READ_ONLY_RULE not in explain_system
    assert question_system == f"{explain_system}\n\n{READ_ONLY_RULE}"
