"""The prompt says that nlp2sql only reads, and drops the default "Intent: select" (#158).

The system prompts never said that nlp2sql only runs read-only queries, and the prompt
labeled every question without an intent keyword "Intent: select", also "Delete all the
cancelled orders.". A model answered that question with a SELECT and explained that "the
intent context specifies a 'select' operation". The OpenAI, Anthropic and Gemini adapters
now end their system prompt with the same rule, and "select", which only comes from
QueryAnalysisService when no keyword matched, gets no line. A model that follows the rule
answers with an empty "sql", which comes back as no query with its reason (#127). The
real SDKs talk to the local fake APIs of ``tests/fakes``.
"""

import json
from collections.abc import Callable
from unittest.mock import AsyncMock, MagicMock

import pytest
from fakes.fake_anthropic import FakeAnthropic
from fakes.fake_gemini import FakeGemini
from fakes.fake_openai import FakeOpenAI

from nlp2sql.adapters.anthropic_adapter import AnthropicAdapter
from nlp2sql.adapters.default_error_classifier import DefaultErrorClassifier
from nlp2sql.adapters.default_repair_policy import DefaultRepairPolicy
from nlp2sql.adapters.gemini_adapter import GeminiAdapter
from nlp2sql.adapters.openai_adapter import OpenAIAdapter
from nlp2sql.core.database_prompts import READ_ONLY_RULE, get_database_hint
from nlp2sql.core.entities import DatabaseType, QueryIntent
from nlp2sql.ports.ai_provider import AIProviderPort
from nlp2sql.services.prompt_assembly_service import PromptAssemblyService
from nlp2sql.services.query_analysis_service import QueryAnalysisService
from nlp2sql.services.query_service import QueryGenerationService
from nlp2sql.utils.semantic_prompt import format_intent_context_lines

ADAPTERS = [OpenAIAdapter, AnthropicAdapter, GeminiAdapter]
DATABASE_TYPES = ["postgres", "mysql", "redshift", "sqlite", "mssql", "oracle", "unknown_db"]

CHANGE_QUESTION = "Delete all the cancelled orders."
# No keyword of any intent, metric, dimension, time grain, filter or operation
PLAIN_QUESTION = "List the stores."
AGGREGATE_QUESTION = "What is the total revenue?"

DECLINE = "nlp2sql only runs read-only queries, so it cannot delete the cancelled orders."
NO_QUERY = "No query: the model did not write SQL for this question"
CHANGE_WARNING = (
    'The question asks to change data ("delete"). nlp2sql only runs read-only queries, so nothing was changed.'
)
SCHEMA_CONTEXT = "Table: orders\nColumns:\n  - id integer NOT NULL\n  - status text NULL"
# The rule goes into every request
MAX_RULE_LENGTH = 700

Fake = FakeOpenAI | FakeAnthropic | FakeGemini


def _prompt(adapter_class: type[AIProviderPort], question: str) -> str:
    """The user prompt the adapter builds for ``question``, as the service assembles it."""
    context = PromptAssemblyService().build_query_context(
        question=question,
        database_type="postgres",
        schema_context=SCHEMA_CONTEXT,
        retrieval_plan=QueryAnalysisService().analyze(question),
        examples=[],
        semantic_context=None,
        sql_intent_plan=None,
        max_tokens=2000,
        temperature=0.1,
    )
    return adapter_class(api_key="test-key")._build_prompt(context)


# ── The rule ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("database_type", DATABASE_TYPES)
@pytest.mark.parametrize("adapter_class", ADAPTERS)
def test_the_system_prompt_ends_with_the_rule(adapter_class: type[AIProviderPort], database_type: str) -> None:
    system_prompt = adapter_class(api_key="test-key")._get_system_prompt(database_type)

    assert system_prompt.endswith(f"\n\n{READ_ONLY_RULE}")
    assert system_prompt.count(READ_ONLY_RULE) == 1
    # The dialect hint is still there, before the rule
    assert get_database_hint(database_type) in system_prompt


@pytest.mark.parametrize("database_type", DATABASE_TYPES)
def test_the_three_adapters_send_the_same_rule(database_type: str) -> None:
    tails = {
        adapter_class(api_key="test-key")._get_system_prompt(database_type).rsplit("\n\n", 1)[1]
        for adapter_class in ADAPTERS
    }

    assert tails == {READ_ONLY_RULE}


def test_the_rule_asks_for_no_sql_and_keeps_reads_answered() -> None:
    assert "only runs read-only queries" in READ_ONLY_RULE
    # GRANT and REVOKE change permissions
    assert "asks to change data, the schema or permissions" in READ_ONLY_RULE
    assert 'return "sql": ""' in READ_ONLY_RULE
    assert '"explanation"' in READ_ONLY_RULE
    assert "Never write a SELECT in place of the change" in READ_ONLY_RULE
    assert "or for only the part that reads" in READ_ONLY_RULE
    # Reads described with the same words are answered
    assert "the biggest drop in orders" in READ_ONLY_RULE
    assert "orders updated in November" in READ_ONLY_RULE
    # A question that asks to explain SQL, a DELETE too, is answered. explain() itself is sent
    # without the rule (tests/test_explain_without_read_only_rule.py)
    assert "or asks to explain SQL" in READ_ONLY_RULE
    assert len(READ_ONLY_RULE) < MAX_RULE_LENGTH


# ── The intent label ───────────────────────────────────────────────────────


def test_select_is_only_the_fallback_of_the_analysis() -> None:
    assert QueryAnalysisService().analyze(PLAIN_QUESTION).intent_context.intent is QueryIntent.SELECT
    assert QueryAnalysisService().analyze(CHANGE_QUESTION).intent_context.intent is QueryIntent.SELECT


def test_select_alone_gives_no_lines() -> None:
    assert format_intent_context_lines({"intent": "select"}) == []
    assert format_intent_context_lines({"intent": "select", "metrics": [], "filters": []}) == []
    assert format_intent_context_lines({}) == []


@pytest.mark.parametrize("intent", [intent for intent in QueryIntent if intent is not QueryIntent.SELECT])
def test_other_intents_keep_their_line(intent: QueryIntent) -> None:
    assert format_intent_context_lines({"intent": intent.value}) == ["Intent Context:", f"- Intent: {intent.value}"]


def test_the_other_lines_keep_their_header_without_the_intent() -> None:
    lines = format_intent_context_lines(
        {
            "intent": "select",
            "metrics": ["orders"],
            "dimensions": ["store"],
            "time_grains": ["month"],
            "filters": ["relative_time_window"],
            "expected_operations": ["join"],
        }
    )

    assert lines == [
        "Intent Context:",
        "- Metrics: orders",
        "- Dimensions: store",
        "- Time grains: month",
        "- Filters: relative_time_window",
        "- Expected operations: join",
    ]


@pytest.mark.parametrize("adapter_class", ADAPTERS)
def test_a_question_with_no_keyword_has_no_intent_context(adapter_class: type[AIProviderPort]) -> None:
    prompt = _prompt(adapter_class, PLAIN_QUESTION)

    assert "Intent:" not in prompt
    assert "Intent Context:" not in prompt
    assert f"Question: {PLAIN_QUESTION}\nDatabase Schema:" in prompt


@pytest.mark.parametrize("adapter_class", ADAPTERS)
def test_a_change_request_keeps_its_metrics_without_the_intent(adapter_class: type[AIProviderPort]) -> None:
    prompt = _prompt(adapter_class, CHANGE_QUESTION)

    assert "Intent:" not in prompt
    assert f"Question: {CHANGE_QUESTION}\nIntent Context:\n- Metrics: orders\nDatabase Schema:" in prompt


@pytest.mark.parametrize("adapter_class", ADAPTERS)
def test_a_change_request_with_a_keyword_of_another_intent_keeps_its_line(adapter_class: type[AIProviderPort]) -> None:
    # Only "select" is dropped: the rule of the system prompt, not the label, covers this one
    prompt = _prompt(adapter_class, "Delete the orders of last month.")

    assert "Intent Context:\n- Intent: filter\n" in prompt


@pytest.mark.parametrize("adapter_class", ADAPTERS)
def test_an_aggregate_question_keeps_its_intent(adapter_class: type[AIProviderPort]) -> None:
    prompt = _prompt(adapter_class, AGGREGATE_QUESTION)

    assert (
        "Intent Context:\n- Intent: aggregate\n- Metrics: total, revenue\n- Expected operations: aggregation\n"
    ) in prompt


def test_the_three_adapters_build_the_same_intent_context() -> None:
    for question in (PLAIN_QUESTION, CHANGE_QUESTION, AGGREGATE_QUESTION):
        assert len({_prompt(adapter_class, question) for adapter_class in ADAPTERS}) == 1, question


# ── A decline, through the real SDKs ───────────────────────────────────────


def _openai(request: pytest.FixtureRequest) -> tuple[AIProviderPort, Fake, str]:
    fake = request.getfixturevalue("fake_openai")
    fake.chat_contents = [json.dumps({"sql": "", "explanation": DECLINE, "confidence": 0.0})]
    return OpenAIAdapter(api_key="test-key"), fake, DECLINE


def _anthropic(request: pytest.FixtureRequest) -> tuple[AIProviderPort, Fake, str]:
    fake = request.getfixturevalue("fake_anthropic")
    fake.sql = ""
    adapter = AnthropicAdapter(api_key="test-key")
    adapter.client = adapter.client.with_options(max_retries=0)
    # The fake Anthropic API explains every answer the same way
    return adapter, fake, "Counts users."


def _gemini(request: pytest.FixtureRequest) -> tuple[AIProviderPort, Fake, str]:
    fake = request.getfixturevalue("fake_gemini")
    fake.contents = [json.dumps({"sql": "", "explanation": DECLINE, "confidence": 0.0})]
    return GeminiAdapter(api_key="test-key"), fake, DECLINE


def _sent(fake: Fake) -> tuple[str, str]:
    """The system prompt and the user prompt of the one generation request."""
    (request,) = [request for request in fake.requests if request["kind"] == "generate"]
    body = request["body"]
    if "messages" in body and "system" in body:
        return body["system"], body["messages"][0]["content"]
    if "systemInstruction" in body:
        return "".join(part["text"] for part in body["systemInstruction"]["parts"]), request["prompt"]
    system = next(message["content"] for message in body["messages"] if message["role"] == "system")
    return system, request["prompt"]


def _service(adapter: AIProviderPort) -> QueryGenerationService:
    """A service that can execute, repair and review, around a real adapter."""
    service = QueryGenerationService(ai_provider=adapter, schema_repository=MagicMock(), llm_validation=True)
    service.schema_manager = MagicMock()
    service.schema_manager.find_relevant_tables = AsyncMock(return_value=[("orders", 0.9)])
    service.schema_manager.get_optimal_schema_context = AsyncMock(return_value=SCHEMA_CONTEXT)
    service._validate_column_names = AsyncMock(return_value=[])
    service.error_classifier = DefaultErrorClassifier()
    service.repair_policy = DefaultRepairPolicy(max_attempts=3)
    service.execution_port = MagicMock()
    service.execution_port.execute_readonly = AsyncMock(return_value={"row_count": 1, "execution_time_ms": 1.0})
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", [_openai, _anthropic, _gemini], ids=["openai", "anthropic", "gemini"])
async def test_a_declined_change_is_no_query_after_one_call(
    provider: Callable[[pytest.FixtureRequest], tuple[AIProviderPort, Fake, str]], request: pytest.FixtureRequest
) -> None:
    adapter, fake, reason = provider(request)
    service = _service(adapter)

    result = await service.generate_sql(
        CHANGE_QUESTION, DatabaseType.POSTGRES, execution_mode="generate_validate_repair"
    )

    system_prompt, prompt = _sent(fake)
    assert system_prompt.endswith(f"\n\n{READ_ONLY_RULE}")
    assert "Intent:" not in prompt
    assert "Intent Context:\n- Metrics: orders" in prompt

    assert result["sql"] == ""
    validation = result["validation"]
    assert validation["is_valid"] is False
    assert validation["errors"] == [f"{NO_QUERY}: {reason}"]
    assert validation["no_query_reason"] == reason
    assert validation["change_request_warning"] == CHANGE_WARNING
    # Not reviewed, executed or repaired: one call
    assert fake.calls("generate") == 1
    assert fake.calls("validate") == 0
    service.execution_port.execute_readonly.assert_not_awaited()
    assert result["metadata"]["repair_attempts"] == []
    assert result["metadata"]["token_usage"]["llm_calls"] == 1
