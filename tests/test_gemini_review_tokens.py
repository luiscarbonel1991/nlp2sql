"""With Gemini, an LLM review that cannot be read counts its tokens (#126).

``GeminiAdapter.validate_query`` read the usage in the same expression that read the answer,
and reading the answer raised first when it was cut at ``max_tokens``, blocked by a safety
filter or empty. The review came back unavailable with no tokens, so the question's
``tokens_used`` and what ``validate()`` reported left out a call that was made. The Anthropic
and OpenAI adapters count those tokens.

The real SDK talks to the local fake Gemini API of ``tests/fakes``: no provider is called.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fakes.fake_gemini import FakeGemini

from nlp2sql.adapters.gemini_adapter import GeminiAdapter
from nlp2sql.client import NLP2SQL
from nlp2sql.core.entities import DatabaseType
from nlp2sql.services.query_service import QueryGenerationService

SQL = "SELECT COUNT(*) FROM users"
SCHEMA_CONTEXT = "Table: users\nColumns:\n  - id integer NOT NULL\n  - is_active boolean NULL"
QUESTION = "How many users are there?"
CUT_JSON = '{"is_valid": tr'
BAD_REQUEST = 400

UNREADABLE_ANSWERS = pytest.mark.parametrize(
    ("finish_reason", "content", "reason"),
    [
        ("MAX_TOKENS", CUT_JSON, "Gemini response truncated at max_tokens (finish_reason=MAX_TOKENS)"),
        ("SAFETY", None, "Gemini blocked the response (finish_reason=SAFETY)"),
        ("STOP", "", "Gemini returned no content (finish_reason=STOP)"),
    ],
    ids=["cut", "blocked", "empty"],
)


def _end_the_review(fake: FakeGemini, finish_reason: str, content: str | None) -> None:
    """How the next review ends; a ``content`` of None keeps the fake's valid verdict."""
    fake.validation_finish_reason = finish_reason
    fake.validation_content = content


def _review_tokens(fake: FakeGemini) -> int:
    return fake.last("validate")["usage"]["totalTokenCount"]


def _service(*, llm_validation: bool = False) -> QueryGenerationService:
    service = QueryGenerationService(
        ai_provider=GeminiAdapter(api_key="test-key"), schema_repository=MagicMock(), llm_validation=llm_validation
    )
    service.schema_manager = MagicMock()
    service.schema_manager.find_relevant_tables = AsyncMock(return_value=[("users", 0.9)])
    service.schema_manager.get_optimal_schema_context = AsyncMock(return_value=SCHEMA_CONTEXT)
    service._validate_column_names = AsyncMock(return_value=[])
    return service


@pytest.mark.asyncio
@UNREADABLE_ANSWERS
async def test_the_review_counts_the_tokens_of_an_answer_it_cannot_read(
    fake_gemini: FakeGemini, finish_reason: str, content: str | None, reason: str
) -> None:
    _end_the_review(fake_gemini, finish_reason, content)

    result = await GeminiAdapter(api_key="test-key").validate_query(SQL, SCHEMA_CONTEXT)

    assert result["is_valid"] is False
    assert result["llm_validation_error"].startswith(reason)
    assert result["errors"] == [f"LLM validation unavailable: {result['llm_validation_error']}"]
    assert result["_tokens_used"] == _review_tokens(fake_gemini)


@pytest.mark.asyncio
async def test_a_review_that_gets_no_answer_has_no_tokens(fake_gemini: FakeGemini) -> None:
    fake_gemini.status = BAD_REQUEST

    result = await GeminiAdapter(api_key="test-key").validate_query(SQL, SCHEMA_CONTEXT)

    assert result["is_valid"] is False
    assert "_tokens_used" not in result


@pytest.mark.asyncio
async def test_a_question_counts_the_tokens_of_a_cut_review(fake_gemini: FakeGemini) -> None:
    _end_the_review(fake_gemini, "MAX_TOKENS", CUT_JSON)

    result = await _service(llm_validation=True).generate_sql(QUESTION, DatabaseType.POSTGRES)

    review_tokens = _review_tokens(fake_gemini)
    generation_tokens = fake_gemini.last("generate")["usage"]["totalTokenCount"]
    # The question keeps its SQL; the review that was not done makes it not valid
    assert result["sql"] == fake_gemini.sql
    assert result["validation"]["is_valid"] is False
    assert result["metadata"]["token_usage"]["validation"] == review_tokens
    assert result["tokens_used"] == generation_tokens + review_tokens


@pytest.mark.asyncio
async def test_validate_reports_the_tokens_of_a_cut_review(fake_gemini: FakeGemini) -> None:
    _end_the_review(fake_gemini, "MAX_TOKENS", CUT_JSON)
    nlp = NLP2SQL(service=_service(), database_type=DatabaseType.POSTGRES)

    validation = await nlp.validate(SQL)

    assert validation["is_valid"] is False
    assert validation["tokens_used"] == _review_tokens(fake_gemini)
