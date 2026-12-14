"""``explain()`` and the LLM review are sent the response budget of a question (#146).

Both sent ``max_tokens`` 1000, whatever ``ProviderConfig(max_tokens=...)`` or
``NLP2SQL_MAX_TOKENS`` said. A review cut at that budget reported correct SQL as not valid,
with a message to raise a ``max_tokens`` that changed nothing, and OpenAI did not even say
that the review was cut. Now ``explain()`` is asked with the ``max_tokens`` and
``temperature`` of a question asked without values of its own, and each built-in
``validate_query`` sends the ``max_tokens`` of such a question: ``ProviderConfig.max_tokens``
(or the adapter's constructor), else ``NLP2SQL_MAX_TOKENS``. ``AIProviderPort`` does not
change, so a value given for one question does not reach that question's review.

The real SDKs talk to the local fake APIs of ``tests/fakes``: no provider is called.
"""

from typing import NamedTuple
from unittest.mock import AsyncMock, MagicMock

import pytest
from fakes.fake_anthropic import FakeAnthropic
from fakes.fake_gemini import FakeGemini
from fakes.fake_openai import FakeOpenAI

from nlp2sql import ProviderConfig, create_ai_provider
from nlp2sql.client import NLP2SQL
from nlp2sql.config.settings import settings
from nlp2sql.core.entities import DatabaseType
from nlp2sql.exceptions import QueryGenerationException
from nlp2sql.ports.ai_provider import AIProviderPort
from nlp2sql.services.query_service import QueryGenerationService

SQL = "SELECT COUNT(*) FROM users"
SCHEMA_CONTEXT = "Table: users\nColumns:\n  - id integer NOT NULL\n  - is_active boolean NULL"
QUESTION = "How many users are there?"

# Three sources, three values that no default equals
CONFIGURED_MAX_TOKENS = 4000
QUESTION_MAX_TOKENS = 777
SETTINGS_MAX_TOKENS, SETTINGS_TEMPERATURE = 3000, 0.4
CONFIGURED_TEMPERATURE = 0.0
# NLP2SQL_MAX_TOKENS when the variable is not set
DEFAULT_MAX_TOKENS = 2000

# Where max_tokens is set: a cut answer names all three
BUDGET_SETTINGS = ("ProviderConfig(max_tokens=...)", "--max-tokens", "NLP2SQL_MAX_TOKENS")
CUT_JSON = '{"is_valid": tr'
WHOLE_APPROVAL = '{"is_valid": true, "errors": [], "warnings": [], "suggestions": []}'
# How each API says that an answer was cut at max_tokens: finish_reason for OpenAI and Gemini,
# stop_reason for Anthropic
CUT_FINISH_REASONS = {"openai": "length", "anthropic": "max_tokens", "gemini": "MAX_TOKENS"}
LOCAL_MODEL = "llama3.2"

Fake = FakeOpenAI | FakeAnthropic | FakeGemini


class Provider(NamedTuple):
    name: str
    fake: Fake


@pytest.fixture(params=["openai", "anthropic", "gemini"])
def provider(request: pytest.FixtureRequest) -> Provider:
    """A provider name and the fake API its SDK talks to."""
    return Provider(request.param, request.getfixturevalue(f"fake_{request.param}"))


@pytest.fixture
def settings_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """What NLP2SQL_MAX_TOKENS and NLP2SQL_TEMPERATURE would set."""
    monkeypatch.setattr(settings, "default_max_tokens", SETTINGS_MAX_TOKENS)
    monkeypatch.setattr(settings, "default_temperature", SETTINGS_TEMPERATURE)


def _adapter(name: str, max_tokens: int | None = None) -> AIProviderPort:
    """The adapter that ``connect(provider=ProviderConfig(...))`` builds."""
    return create_ai_provider(ProviderConfig(provider=name, api_key="test-key", max_tokens=max_tokens))


def _service(provider: AIProviderPort, *, llm_validation: bool = False) -> QueryGenerationService:
    service = QueryGenerationService(ai_provider=provider, schema_repository=MagicMock(), llm_validation=llm_validation)
    service.schema_manager = MagicMock()
    service.schema_manager.find_relevant_tables = AsyncMock(return_value=[("users", 0.9)])
    service.schema_manager.get_optimal_schema_context = AsyncMock(return_value=SCHEMA_CONTEXT)
    service._validate_column_names = AsyncMock(return_value=[])
    return service


def _client(provider: AIProviderPort, *, llm_validation: bool = False) -> NLP2SQL:
    """What ``connect()`` builds, without the database."""
    return NLP2SQL(service=_service(provider, llm_validation=llm_validation), database_type=DatabaseType.POSTGRES)


def _budget(provider: Provider, kind: str) -> int:
    """The max_tokens of the last request of ``kind``: "generate" (questions, explain) or "validate"."""
    body = [request for request in provider.fake.requests if request["kind"] == kind][-1]["body"]
    if provider.name == "gemini":
        return body["generationConfig"]["maxOutputTokens"]
    if provider.name == "openai":
        return body["max_completion_tokens"]
    return body["max_tokens"]


def _cut_the_review(provider: Provider) -> None:
    """Make the next review end at max_tokens with half a verdict."""
    provider.fake.validation_content = CUT_JSON
    if provider.name == "anthropic":
        # The fake Anthropic API ends every answer with the same stop_reason
        provider.fake.stop_reason = CUT_FINISH_REASONS["anthropic"]
    else:
        provider.fake.validation_finish_reason = CUT_FINISH_REASONS[provider.name]


def _cut_the_answers(provider: Provider) -> None:
    """Make the next answers to questions and to ``explain()`` end at max_tokens."""
    if provider.name == "anthropic":
        provider.fake.stop_reason = CUT_FINISH_REASONS["anthropic"]
    else:
        provider.fake.finish_reason = CUT_FINISH_REASONS[provider.name]


class TestTheReviewBudget:
    """``validate_query`` of the built-in adapters, as ``validate()`` and ``llm_validation`` call it."""

    @pytest.mark.asyncio
    async def test_the_configured_max_tokens(self, provider: Provider) -> None:
        await _adapter(provider.name, CONFIGURED_MAX_TOKENS).validate_query(SQL, SCHEMA_CONTEXT)

        assert _budget(provider, "validate") == CONFIGURED_MAX_TOKENS

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("settings_values")
    async def test_nlp2sql_max_tokens_when_nothing_was_configured(self, provider: Provider) -> None:
        await _adapter(provider.name).validate_query(SQL, SCHEMA_CONTEXT)

        assert _budget(provider, "validate") == SETTINGS_MAX_TOKENS

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("settings_values")
    async def test_a_configured_max_tokens_of_zero_is_not_given(self, provider: Provider) -> None:
        """The rule of a question: 0 counts as not given."""
        await _adapter(provider.name, 0).validate_query(SQL, SCHEMA_CONTEXT)

        assert _budget(provider, "validate") == SETTINGS_MAX_TOKENS

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("generation_environment")
    async def test_by_default_the_budget_of_a_question(self, provider: Provider) -> None:
        """NLP2SQL_MAX_TOKENS unset: 2000, whatever the shell exports; it was a fixed 1000."""
        await _adapter(provider.name).validate_query(SQL, SCHEMA_CONTEXT)

        assert _budget(provider, "validate") == DEFAULT_MAX_TOKENS


class TestTheReviewOfAQuestion:
    """With ``llm_validation``, the review of a question gets the budget of its generation."""

    @pytest.mark.asyncio
    async def test_from_provider_config(self, provider: Provider) -> None:
        nlp = _client(_adapter(provider.name, CONFIGURED_MAX_TOKENS), llm_validation=True)

        result = await nlp.ask(QUESTION)

        assert result.validation["llm_validation"] is True
        assert _budget(provider, "generate") == CONFIGURED_MAX_TOKENS
        assert _budget(provider, "validate") == CONFIGURED_MAX_TOKENS

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("settings_values")
    async def test_from_nlp2sql_max_tokens(self, provider: Provider) -> None:
        nlp = _client(_adapter(provider.name), llm_validation=True)

        await nlp.ask(QUESTION)

        assert _budget(provider, "generate") == SETTINGS_MAX_TOKENS
        assert _budget(provider, "validate") == SETTINGS_MAX_TOKENS

    @pytest.mark.asyncio
    async def test_a_value_given_for_one_question_does_not_reach_its_review(self, fake_openai: FakeOpenAI) -> None:
        """The port gives the review no budget: it keeps the provider's."""
        service = _service(_adapter("openai", CONFIGURED_MAX_TOKENS), llm_validation=True)

        await service.generate_sql(QUESTION, DatabaseType.POSTGRES, max_tokens=QUESTION_MAX_TOKENS)

        openai = Provider("openai", fake_openai)
        assert _budget(openai, "generate") == QUESTION_MAX_TOKENS
        assert _budget(openai, "validate") == CONFIGURED_MAX_TOKENS

    @pytest.mark.asyncio
    async def test_a_provider_with_the_two_argument_validate_query_keeps_working(
        self, mock_ai_provider: AIProviderPort
    ) -> None:
        mock_ai_provider.validate_query = AsyncMock(wraps=mock_ai_provider.validate_query)
        nlp = _client(mock_ai_provider, llm_validation=True)

        result = await nlp.ask(QUESTION)
        validation = await nlp.validate(SQL)

        assert result.is_valid is True
        assert result.validation["llm_validation"] is True
        assert validation["is_valid"] is True
        assert validation["tokens_used"] == 0
        assert [call.args for call in mock_ai_provider.validate_query.await_args_list] == [
            (result.sql, SCHEMA_CONTEXT),
            (SQL, SCHEMA_CONTEXT),
        ]


class TestACutReview:
    """A review cut at max_tokens is not an approval, and says that it was cut."""

    @pytest.mark.asyncio
    async def test_is_not_valid_and_says_it_was_cut(self, provider: Provider) -> None:
        adapter = _adapter(provider.name)
        _cut_the_review(provider)

        result = await adapter.validate_query(SQL, SCHEMA_CONTEXT)

        reason = result["llm_validation_error"]
        assert result["is_valid"] is False
        assert "truncated at max_tokens" in reason
        assert result["errors"] == [f"LLM validation unavailable: {reason}"]

    @pytest.mark.asyncio
    async def test_names_the_settings_of_max_tokens(self, provider: Provider) -> None:
        adapter = _adapter(provider.name)
        _cut_the_review(provider)

        result = await adapter.validate_query(SQL, SCHEMA_CONTEXT)

        assert all(setting in result["llm_validation_error"] for setting in BUDGET_SETTINGS)

    @pytest.mark.asyncio
    async def test_openai_checks_the_cut_before_it_reads_the_verdict(self, fake_openai: FakeOpenAI) -> None:
        """A cut review whose text happens to be a whole verdict that approves the query is still cut."""
        adapter = _adapter("openai")
        fake_openai.validation_content = WHOLE_APPROVAL
        fake_openai.validation_finish_reason = CUT_FINISH_REASONS["openai"]

        result = await adapter.validate_query(SQL, SCHEMA_CONTEXT)

        assert result["is_valid"] is False
        assert "truncated at max_tokens" in result["llm_validation_error"]

    @pytest.mark.asyncio
    async def test_openai_keeps_the_tokens_of_a_cut_review(self, fake_openai: FakeOpenAI) -> None:
        """It read the cut text as JSON and reported "the model's answer is not JSON"."""
        adapter = _adapter("openai")
        _cut_the_review(Provider("openai", fake_openai))

        result = await adapter.validate_query(SQL, SCHEMA_CONTEXT)

        assert "not JSON" not in result["llm_validation_error"]
        assert result["_tokens_used"] == fake_openai.chat_tokens()

    @pytest.mark.asyncio
    async def test_inside_a_question_the_sql_is_kept(self, fake_openai: FakeOpenAI) -> None:
        adapter = _adapter("openai")
        _cut_the_review(Provider("openai", fake_openai))

        result = await _client(adapter, llm_validation=True).ask(QUESTION)

        assert result.sql == fake_openai.sql
        assert result.is_valid is False
        assert "truncated at max_tokens" in result.validation["llm_validation_error"]
        # The generation and the cut review
        assert result.tokens_used == fake_openai.chat_tokens()
        assert result.metadata["token_usage"]["llm_calls"] == len(fake_openai.requests)


class TestExplain:
    """``explain()`` asks with the ``max_tokens`` and ``temperature`` of a question asked without its own."""

    @pytest.mark.asyncio
    async def test_the_configured_max_tokens(self, provider: Provider) -> None:
        result = await _client(_adapter(provider.name, CONFIGURED_MAX_TOKENS)).explain(SQL)

        assert result["explanation"]
        assert _budget(provider, "generate") == CONFIGURED_MAX_TOKENS

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("settings_values")
    async def test_nlp2sql_max_tokens_when_nothing_was_configured(self, provider: Provider) -> None:
        await _client(_adapter(provider.name)).explain(SQL)

        assert _budget(provider, "generate") == SETTINGS_MAX_TOKENS

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("settings_values")
    async def test_a_model_that_takes_a_temperature_gets_the_configured_one(self, fake_openai: FakeOpenAI) -> None:
        local_model = ProviderConfig(
            provider="openai",
            api_key="local",
            base_url=fake_openai.base_url,
            model=LOCAL_MODEL,
            max_tokens=CONFIGURED_MAX_TOKENS,
            temperature=CONFIGURED_TEMPERATURE,
        )

        await _client(create_ai_provider(local_model)).explain(SQL)

        body = fake_openai.requests[-1]["body"]
        assert body["max_tokens"] == CONFIGURED_MAX_TOKENS
        assert body["temperature"] == CONFIGURED_TEMPERATURE

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("settings_values")
    async def test_settings_decide_for_a_provider_without_values_of_its_own(
        self, mock_ai_provider: AIProviderPort
    ) -> None:
        mock_ai_provider.generate_query = AsyncMock(wraps=mock_ai_provider.generate_query)

        await _client(mock_ai_provider).explain(SQL)

        context = mock_ai_provider.generate_query.await_args.args[0]
        assert (context.max_tokens, context.temperature) == (SETTINGS_MAX_TOKENS, SETTINGS_TEMPERATURE)

    @pytest.mark.asyncio
    async def test_the_default_temperature_is_still_that_of_a_question(self, mock_ai_provider: AIProviderPort) -> None:
        """NLP2SQL_TEMPERATURE, 0.1 by default: the temperature explain() always sent."""
        mock_ai_provider.generate_query = AsyncMock(wraps=mock_ai_provider.generate_query)

        await _client(mock_ai_provider).explain(SQL)

        context = mock_ai_provider.generate_query.await_args.args[0]
        assert context.temperature == settings.default_temperature

    @pytest.mark.asyncio
    async def test_a_cut_explanation_names_the_settings_of_max_tokens(self, provider: Provider) -> None:
        _cut_the_answers(provider)

        with pytest.raises(QueryGenerationException) as raised:
            await _client(_adapter(provider.name)).explain(SQL)

        assert "truncated at max_tokens" in str(raised.value)
        assert all(setting in str(raised.value) for setting in BUDGET_SETTINGS)
