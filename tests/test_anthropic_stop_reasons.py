"""The Anthropic adapter reads the stop reason before the answer.

A turn that did not end with a complete answer fails on the first call and is not asked for
again: the same request would stop the same way.

- ``model_context_window_exceeded`` (Claude 4.5 and later): the prompt and the answer filled
  the context window. The adapter parsed the cut answer, asked again with the same request and
  reported invalid JSON. It is now the ``TokenLimitException`` that the token check before the
  call raises, and its numbers mean the same: the prompt's tokens, and the context limit minus
  the request's ``max_tokens``.
- ``pause_turn``, ``tool_use`` and ``stop_sequence``: nlp2sql sends no tools and no stop
  sequences, so such a turn is not an answer. It was read as one.
- Any other stop reason but ``end_turn`` is named in the format error, and a successful answer
  returns its stop reason in the metadata, as the other adapters return ``finish_reason``.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fakes.fake_anthropic import FakeAnthropic

from nlp2sql.adapters._provider_errors import FORMAT_RETRY_ATTEMPTS
from nlp2sql.adapters.anthropic_adapter import AnthropicAdapter
from nlp2sql.exceptions import ProviderException, ProviderResponseFormatError, TokenLimitException
from nlp2sql.ports.ai_provider import QueryContext

SQL = "SELECT COUNT(*) FROM users"
SCHEMA = "Table: users\nColumns:\n  - id integer NOT NULL"
ANSWER = json.dumps({"sql": SQL, "explanation": "Counts users.", "confidence": 0.9})
VERDICT = json.dumps({"is_valid": True, "issues": [], "suggestions": [], "complexity": "simple"})
CUT_ANSWER = '{"sql": "SELECT COUNT(*) FROM us'
# What json.loads says of CUT_ANSWER
CUT_ANSWER_ERROR = "Unterminated string starting at: line 1 column 9 (char 8)"
CUT_VERDICT = '{"is_valid": tr'
TOKENS = 15
CONTEXT_LIMIT = 200_000
INPUT_TOKENS = 198_800
OUTPUT_TOKENS = 1_200
CONTEXT_WINDOW = (
    "Claude reached the model's context window before finishing the answer "
    "(stop_reason=model_context_window_exceeded, 198800 input tokens); send a smaller prompt, for example "
    "with a lower NLP2SQL_MAX_SCHEMA_TOKENS, or use a model with a larger context window"
)
CONTEXT_WINDOW_START = "Claude reached the model's context window before finishing the answer"
UNEXPECTED = ["pause_turn", "tool_use", "stop_sequence"]
FUTURE = "a_future_reason"


def _unexpected(stop_reason: str) -> str:
    return (
        f"Claude stopped with stop_reason={stop_reason}, which nlp2sql does not expect: "
        "it sends no tools and no stop sequences"
    )


def _thinking() -> SimpleNamespace:
    return SimpleNamespace(type="thinking", thinking="", signature="sig")


def _text(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text, citations=None)


def _message(
    blocks: list[SimpleNamespace], stop_reason: str | None, input_tokens: int = 10, output_tokens: int = 5
) -> SimpleNamespace:
    usage = SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens)
    return SimpleNamespace(content=blocks, stop_reason=stop_reason, usage=usage)


def _adapter(*messages: SimpleNamespace) -> AnthropicAdapter:
    """An adapter whose API calls return ``messages``, one per call."""
    adapter = AnthropicAdapter(api_key="test-key")
    adapter.client.messages.create = MagicMock(side_effect=list(messages))
    return adapter


def _context(max_tokens: int = 2000) -> QueryContext:
    return QueryContext(
        question="How many users are there?",
        database_type="postgres",
        schema_context=SCHEMA,
        examples=[],
        max_tokens=max_tokens,
    )


def _sdk_adapter() -> AnthropicAdapter:
    """An adapter on the real SDK, talking to the fake API, with the SDK's own retries off."""
    adapter = AnthropicAdapter(api_key="test-key")
    adapter.client = adapter.client.with_options(max_retries=0)
    return adapter


# ── The context window ─────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("max_tokens", [2000, 1000], ids=["ask", "explain"])
async def test_generation_cut_at_the_context_window_is_a_token_limit_error(
    monkeypatch: pytest.MonkeyPatch, max_tokens: int
) -> None:
    cut = _message([_thinking(), _text(CUT_ANSWER)], "model_context_window_exceeded", INPUT_TOKENS, OUTPUT_TOKENS)
    adapter = _adapter(cut)
    monkeypatch.setattr(adapter, "get_max_context_size", lambda: CONTEXT_LIMIT)

    with pytest.raises(TokenLimitException) as raised:
        await adapter.generate_query(_context(max_tokens))

    assert str(raised.value) == CONTEXT_WINDOW
    # Raising max_tokens leaves less room for the prompt: the message does not suggest it
    assert "raise max_tokens" not in str(raised.value)
    assert raised.value.tokens_used == INPUT_TOKENS
    assert raised.value.max_tokens == CONTEXT_LIMIT - max_tokens
    assert raised.value.details == {"tokens_used": INPUT_TOKENS, "max_tokens": CONTEXT_LIMIT - max_tokens}
    # Not asked for again: the same prompt would leave the same room
    assert adapter.client.messages.create.call_count == 1


@pytest.mark.asyncio
async def test_the_context_window_error_has_the_limit_of_the_check_before_the_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _adapter(_message([_text(CUT_ANSWER)], "model_context_window_exceeded"))
    context = _context(1500)

    with pytest.raises(TokenLimitException) as after_the_call:
        await adapter.generate_query(context)
    # A prompt as large as the window fails the estimate, which makes no call
    monkeypatch.setattr(adapter, "get_token_count", lambda text: adapter.get_max_context_size())
    with pytest.raises(TokenLimitException) as before_the_call:
        await adapter._validate_token_count(context)

    assert after_the_call.value.max_tokens == before_the_call.value.max_tokens
    assert after_the_call.value.max_tokens == adapter.get_max_context_size() - context.max_tokens


def test_a_response_parsed_without_the_request_budget_takes_the_adapter_budget() -> None:
    adapter = AnthropicAdapter(api_key="test-key", max_tokens=3000)

    with pytest.raises(TokenLimitException) as raised:
        adapter._parse_response(_message([_text(CUT_ANSWER)], "model_context_window_exceeded"))

    assert raised.value.max_tokens == adapter.get_max_context_size() - adapter.max_tokens


@pytest.mark.parametrize(
    ("model", "note"),
    [
        (
            "claude-unlisted-test",
            " (claude-unlisted-test is not in nlp2sql's context table; a 200000-token window was assumed)",
        ),
        ("claude-sonnet-5", ""),
    ],
    ids=["unlisted", "listed"],
)
def test_the_context_window_error_names_an_assumed_window(model: str, note: str) -> None:
    # Its max_tokens comes from the window, like the estimate's error, so it names the
    # assumption in the same words when the model is not in the context table
    adapter = AnthropicAdapter(api_key="test-key", model=model)

    with pytest.raises(TokenLimitException) as raised:
        adapter._parse_response(_message([_text(CUT_ANSWER)], "model_context_window_exceeded"))

    assert str(raised.value).endswith(f"or use a model with a larger context window{note}")


@pytest.mark.asyncio
async def test_validation_cut_at_the_context_window_is_reported_and_its_tokens_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cut = _message([_text(CUT_VERDICT)], "model_context_window_exceeded")
    adapter = _adapter(cut)
    check = MagicMock(wraps=adapter._check_stop_reason)
    monkeypatch.setattr(adapter, "_check_stop_reason", check)

    result = await adapter.validate_query(SQL, SCHEMA)

    assert result["is_valid"] is False
    assert result["llm_validation_error"].startswith(CONTEXT_WINDOW_START)
    assert result["errors"] == [f"LLM validation unavailable: {result['llm_validation_error']}"]
    assert result["_tokens_used"] == TOKENS
    assert adapter.client.messages.create.call_count == 1
    # The error's limit is the window minus the max_tokens of the validation request
    check.assert_called_once_with(cut, adapter.client.messages.create.call_args.kwargs["max_tokens"])


# ── Stop reasons that nlp2sql's requests cannot get ────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", UNEXPECTED)
async def test_generation_does_not_read_a_turn_that_stopped_for_tools_or_a_stop_sequence(stop_reason: str) -> None:
    # Even text that parses is not read: the turn is not an answer
    adapter = _adapter(_message([_text(ANSWER)], stop_reason))

    with pytest.raises(ProviderException) as raised:
        await adapter.generate_query(_context())

    assert type(raised.value) is ProviderException
    assert str(raised.value) == _unexpected(stop_reason)
    assert adapter.client.messages.create.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", UNEXPECTED)
async def test_validation_does_not_read_a_turn_that_stopped_for_tools_or_a_stop_sequence(stop_reason: str) -> None:
    adapter = _adapter(_message([_text(VERDICT)], stop_reason))

    result = await adapter.validate_query(SQL, SCHEMA)

    assert result["is_valid"] is False
    assert result["llm_validation_error"] == _unexpected(stop_reason)
    assert result["_tokens_used"] == TOKENS
    assert adapter.client.messages.create.call_count == 1


# ── Other stop reasons ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("stop_reason", "note"),
    [("end_turn", ""), (None, ""), (FUTURE, f" (stop_reason={FUTURE})")],
    ids=["end_turn", "none", "other"],
)
def test_the_format_errors_name_a_stop_reason_other_than_end_turn(stop_reason: str | None, note: str) -> None:
    adapter = AnthropicAdapter(api_key="test-key")

    with pytest.raises(ProviderResponseFormatError) as invalid_json:
        adapter._parse_response(_message([_text(CUT_ANSWER)], stop_reason))
    with pytest.raises(ProviderResponseFormatError) as missing_sql:
        adapter._parse_response(_message([_text('{"query": "SELECT 1"}')], stop_reason))

    assert str(invalid_json.value) == f"Invalid JSON response{note}: {CUT_ANSWER_ERROR}"
    assert str(missing_sql.value) == f"Response missing required 'sql' field{note}"


@pytest.mark.asyncio
async def test_a_format_error_with_another_stop_reason_is_still_asked_for_again() -> None:
    adapter = _adapter(_message([_text(CUT_ANSWER)], FUTURE), _message([_text(ANSWER)], "end_turn"))

    response = await adapter.generate_query(_context())

    assert response.sql == SQL
    assert response.metadata["format_retries"] == 1
    assert adapter.client.messages.create.call_count == FORMAT_RETRY_ATTEMPTS


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", ["end_turn", FUTURE])
async def test_a_successful_answer_returns_its_stop_reason(stop_reason: str) -> None:
    adapter = _adapter(_message([_text(ANSWER)], stop_reason))

    response = await adapter.generate_query(_context())

    assert response.sql == SQL
    assert response.metadata["stop_reason"] == stop_reason


# ── Through the real SDK ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_sdk_passes_the_context_window_stop_reason_through(fake_anthropic: FakeAnthropic) -> None:
    fake_anthropic.stop_reason = "model_context_window_exceeded"
    adapter = _sdk_adapter()

    with pytest.raises(TokenLimitException) as raised:
        await adapter.generate_query(_context())
    result = await adapter.validate_query(SQL, SCHEMA)

    assert fake_anthropic.calls("generate") == 1
    assert fake_anthropic.calls("validate") == 1
    # The fake counts a quarter of the request body's characters as input tokens
    assert raised.value.tokens_used == len(json.dumps(fake_anthropic.requests[0]["body"])) // 4
    assert raised.value.max_tokens == adapter.get_max_context_size() - _context().max_tokens
    assert result["is_valid"] is False
    assert result["llm_validation_error"].startswith(CONTEXT_WINDOW_START)
    assert result["_tokens_used"] > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", UNEXPECTED)
async def test_the_sdk_turn_that_stopped_for_tools_is_not_read(fake_anthropic: FakeAnthropic, stop_reason: str) -> None:
    fake_anthropic.stop_reason = stop_reason
    adapter = _sdk_adapter()

    with pytest.raises(ProviderException) as raised:
        await adapter.generate_query(_context())

    assert type(raised.value) is ProviderException
    assert str(raised.value) == _unexpected(stop_reason)
    assert fake_anthropic.calls("generate") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", ["end_turn", FUTURE])
async def test_the_sdk_answer_returns_its_stop_reason(fake_anthropic: FakeAnthropic, stop_reason: str) -> None:
    fake_anthropic.stop_reason = stop_reason
    adapter = _sdk_adapter()

    response = await adapter.generate_query(_context())
    result = await adapter.validate_query(SQL, SCHEMA)

    assert response.sql == fake_anthropic.sql
    assert response.metadata["stop_reason"] == stop_reason
    assert result["is_valid"] is True
