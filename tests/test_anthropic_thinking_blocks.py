"""The Anthropic adapter reads its answer from the ``text`` blocks of a response.

claude-sonnet-5, the default model, can think when the request has no ``thinking`` field.
It then puts a ``thinking`` block (empty with the default display) before the answer. The
adapter read ``content[0].text``, so those answers failed with "'ThinkingBlock' object has
no attribute 'text'", in SQL generation and in validation, and were never asked for again.

Most blocks here are stand-ins with the attributes of the SDK classes, so the tests run on
any ``anthropic`` version. The fake API tests let the real SDK build its own blocks.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import anthropic
import pytest
from fakes.fake_anthropic import FakeAnthropic

from nlp2sql.adapters._provider_errors import FORMAT_RETRY_ATTEMPTS
from nlp2sql.adapters.anthropic_adapter import AnthropicAdapter
from nlp2sql.exceptions import ProviderException, ProviderRequestError, ProviderResponseFormatError, TokenLimitException
from nlp2sql.ports.ai_provider import QueryContext

SQL = "SELECT COUNT(*) FROM users"
SCHEMA = "Table: users\nColumns:\n  - id integer NOT NULL"
ANSWER = json.dumps({"sql": SQL, "explanation": "Counts users.", "confidence": 0.9})
VERDICT = json.dumps({"is_valid": True, "issues": [], "suggestions": [], "complexity": "simple"})
TOKENS = 15
TRUNCATED = (
    "Response truncated at max_tokens (stop_reason=max_tokens); "
    "raise max_tokens with ProviderConfig(max_tokens=...), --max-tokens or NLP2SQL_MAX_TOKENS"
)
DECLINED = "Claude declined to answer (stop_reason=refusal)"
ONLY_THINKING = "Response has no text (stop_reason=end_turn, block types: thinking)"
CONTEXT_WINDOW = (
    "Claude reached the model's context window before finishing the answer "
    "(stop_reason=model_context_window_exceeded, 10 input tokens); send a smaller prompt, for example "
    "with a lower NLP2SQL_MAX_SCHEMA_TOKENS, or use a model with a larger context window"
)


def _thinking(text: str = "") -> SimpleNamespace:
    return SimpleNamespace(type="thinking", thinking=text, signature="sig")


def _redacted() -> SimpleNamespace:
    return SimpleNamespace(type="redacted_thinking", data="opaque")


def _text(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text, citations=None)


def _message(blocks: list[SimpleNamespace], stop_reason: str = "end_turn") -> SimpleNamespace:
    usage = SimpleNamespace(input_tokens=10, output_tokens=5)
    return SimpleNamespace(content=blocks, stop_reason=stop_reason, usage=usage)


def _adapter(*messages: SimpleNamespace) -> AnthropicAdapter:
    """An adapter whose API calls return ``messages``, one per call."""
    adapter = AnthropicAdapter(api_key="test-key")
    adapter.client.messages.create = MagicMock(side_effect=list(messages))
    return adapter


def _context() -> QueryContext:
    return QueryContext(
        question="How many users are there?", database_type="postgres", schema_context=SCHEMA, examples=[]
    )


def _halves(text: str) -> list[SimpleNamespace]:
    middle = len(text) // 2
    return [_text(text[:middle]), _text(text[middle:])]


BEFORE_THE_ANSWER = pytest.mark.parametrize(
    "block",
    [_thinking(), _thinking("Count the rows of users."), _redacted(), SimpleNamespace(type="a_future_block")],
    ids=["thinking", "thinking-summarized", "redacted_thinking", "other-type"],
)


# ── SQL generation ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
@BEFORE_THE_ANSWER
async def test_generation_reads_the_answer_after_a_non_text_block(block: SimpleNamespace) -> None:
    adapter = _adapter(_message([block, _text(ANSWER)]))

    response = await adapter.generate_query(_context())

    assert response.sql == SQL
    assert adapter.client.messages.create.call_count == 1
    assert response.metadata["format_retries"] == 0
    assert response.tokens_used == TOKENS


@pytest.mark.asyncio
async def test_generation_joins_the_text_blocks() -> None:
    adapter = _adapter(_message([_thinking(), *_halves(ANSWER)]))

    response = await adapter.generate_query(_context())

    assert response.sql == SQL
    assert response.metadata["raw_response"] == ANSWER


@pytest.mark.asyncio
async def test_generation_reads_the_answer_after_several_thinking_blocks() -> None:
    adapter = _adapter(_message([_thinking(), _thinking("Join orders."), _text(ANSWER)]))

    response = await adapter.generate_query(_context())

    assert response.sql == SQL
    assert adapter.client.messages.create.call_count == 1


@pytest.mark.asyncio
async def test_generation_without_a_text_block_is_a_format_error_that_names_the_blocks() -> None:
    adapter = _adapter(*[_message([_thinking()]) for _ in range(FORMAT_RETRY_ATTEMPTS)])

    with pytest.raises(ProviderResponseFormatError) as raised:
        await adapter.generate_query(_context())

    assert str(raised.value) == ONLY_THINKING
    # Asked for again once, like any malformed answer; the tokens of both answers count
    assert adapter.client.messages.create.call_count == FORMAT_RETRY_ATTEMPTS
    assert raised.value.details["tokens_used"] == FORMAT_RETRY_ATTEMPTS * TOKENS


@pytest.mark.asyncio
async def test_generation_asks_again_after_an_answer_with_only_thinking() -> None:
    adapter = _adapter(_message([_thinking()]), _message([_thinking(), _text(ANSWER)]))

    response = await adapter.generate_query(_context())

    assert response.sql == SQL
    assert response.metadata["format_retries"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_reason", "error", "message"),
    [
        ("max_tokens", ProviderException, TRUNCATED),
        ("refusal", ProviderRequestError, DECLINED),
        ("model_context_window_exceeded", TokenLimitException, CONTEXT_WINDOW),
    ],
)
async def test_generation_cut_or_refused_while_thinking_keeps_its_error(
    stop_reason: str, error: type[ProviderException], message: str
) -> None:
    adapter = _adapter(_message([_thinking()], stop_reason))

    with pytest.raises(error) as raised:
        await adapter.generate_query(_context())

    assert str(raised.value) == message
    assert not isinstance(raised.value, ProviderResponseFormatError)
    assert adapter.client.messages.create.call_count == 1


# ── SQL validation ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
@BEFORE_THE_ANSWER
async def test_validation_reads_the_verdict_after_a_non_text_block(block: SimpleNamespace) -> None:
    adapter = _adapter(_message([block, _text(VERDICT)]))

    result = await adapter.validate_query(SQL, SCHEMA)

    assert result["is_valid"] is True
    assert "llm_validation_error" not in result
    assert result["_tokens_used"] == TOKENS


@pytest.mark.asyncio
async def test_validation_joins_the_text_blocks() -> None:
    adapter = _adapter(_message([_thinking(), *_halves(VERDICT)]))

    result = await adapter.validate_query(SQL, SCHEMA)

    assert result["is_valid"] is True
    assert "llm_validation_error" not in result


@pytest.mark.asyncio
async def test_validation_reads_the_verdict_after_several_thinking_blocks() -> None:
    adapter = _adapter(_message([_thinking(), _thinking("Check the columns."), _text(VERDICT)]))

    result = await adapter.validate_query(SQL, SCHEMA)

    assert result["is_valid"] is True
    assert "llm_validation_error" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stop_reason", "reason"),
    [
        ("end_turn", ONLY_THINKING),
        ("max_tokens", TRUNCATED),
        ("refusal", DECLINED),
        ("model_context_window_exceeded", CONTEXT_WINDOW),
    ],
)
async def test_validation_without_a_text_block_is_not_an_approval(stop_reason: str, reason: str) -> None:
    adapter = _adapter(_message([_thinking()], stop_reason))

    result = await adapter.validate_query(SQL, SCHEMA)

    assert result["is_valid"] is False
    assert result["llm_validation_error"] == reason
    # The call was made: its tokens still count
    assert result["_tokens_used"] == TOKENS
    assert adapter.client.messages.create.call_count == 1


# ── The blocks the real SDK builds ─────────────────────────────────────────

SDK_BLOCKS = {
    "thinking": ({"type": "thinking", "thinking": "", "signature": "sig"}, "ThinkingBlock"),
    "redacted_thinking": ({"type": "redacted_thinking", "data": "opaque"}, "RedactedThinkingBlock"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(SDK_BLOCKS))
async def test_the_sdk_blocks_of_a_thinking_model_are_skipped(fake_anthropic: FakeAnthropic, kind: str) -> None:
    wire_block, class_name = SDK_BLOCKS[kind]
    block_class = getattr(anthropic.types, class_name, None)
    if block_class is None:
        pytest.skip(f"anthropic {anthropic.__version__} has no {class_name}")
    fake_anthropic.leading_blocks = [wire_block]
    adapter = AnthropicAdapter(api_key="test-key")
    adapter.client = adapter.client.with_options(max_retries=0)

    response = await adapter.generate_query(_context())
    result = await adapter.validate_query(SQL, SCHEMA)
    message = await adapter._create_message(system="", messages=[{"role": "user", "content": "?"}], max_tokens=10)

    assert response.sql == fake_anthropic.sql
    assert result["is_valid"] is True
    # The SDK's own block comes first, and it has no text to read
    assert isinstance(message.content[0], block_class)
    assert not hasattr(message.content[0], "text")
