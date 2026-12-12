"""``ProviderConfig(max_tokens=..., temperature=...)`` reaches the request of ``ask()``.

Regression: the query service took both values from Settings whenever the question gave
none, so the ones of ``ProviderConfig`` (or of an adapter's constructor) were stored by the
adapter and never sent.

The real SDKs talk to the local fake APIs of ``tests/fakes``: no provider is called.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fakes.fake_anthropic import FakeAnthropic
from fakes.fake_gemini import FakeGemini
from fakes.fake_openai import FakeOpenAI

from nlp2sql import ProviderConfig, create_ai_provider
from nlp2sql.adapters.anthropic_adapter import AnthropicAdapter
from nlp2sql.adapters.gemini_adapter import GeminiAdapter
from nlp2sql.adapters.openai_adapter import OpenAIAdapter
from nlp2sql.client import NLP2SQL
from nlp2sql.config.settings import settings
from nlp2sql.core.entities import DatabaseType
from nlp2sql.ports.ai_provider import AIProviderPort
from nlp2sql.services.query_service import GenerationParameters, QueryGenerationService

SCHEMA_CONTEXT = "Table: users\nColumns:\n  - id integer NOT NULL\n  - is_active boolean NULL"
QUESTION = "How many users are there?"
LOCAL_MODEL = "llama3.2"

# Three sources, three pairs of values that no default equals
CONFIGURED_MAX_TOKENS, CONFIGURED_TEMPERATURE = 4000, 0.0
QUESTION_MAX_TOKENS, QUESTION_TEMPERATURE = 777, 0.7
SETTINGS_MAX_TOKENS, SETTINGS_TEMPERATURE = 1234, 0.4

ADAPTERS = [OpenAIAdapter, AnthropicAdapter, GeminiAdapter]


def _service(provider: AIProviderPort) -> QueryGenerationService:
    service = QueryGenerationService(ai_provider=provider, schema_repository=MagicMock())
    service.schema_manager = MagicMock()
    service.schema_manager.find_relevant_tables = AsyncMock(return_value=[("users", 0.9)])
    service.schema_manager.get_optimal_schema_context = AsyncMock(return_value=SCHEMA_CONTEXT)
    service._validate_column_names = AsyncMock(return_value=[])
    return service


def _client(config: ProviderConfig) -> NLP2SQL:
    """What ``connect(provider=config)`` builds, without the database."""
    return NLP2SQL(service=_service(create_ai_provider(config)), database_type=DatabaseType.POSTGRES)


def _local_model(base_url: str, *, max_tokens: int | None = None, temperature: float | None = None) -> ProviderConfig:
    """An open model behind an OpenAI-compatible endpoint: it is sent max_tokens and temperature."""
    return ProviderConfig(
        provider="openai",
        api_key="local",
        base_url=base_url,
        model=LOCAL_MODEL,
        max_tokens=max_tokens,
        temperature=temperature,
    )


def _configured_local_model(base_url: str) -> ProviderConfig:
    return _local_model(base_url, max_tokens=CONFIGURED_MAX_TOKENS, temperature=CONFIGURED_TEMPERATURE)


@pytest.fixture
def settings_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """What NLP2SQL_MAX_TOKENS and NLP2SQL_TEMPERATURE would set."""
    monkeypatch.setattr(settings, "default_max_tokens", SETTINGS_MAX_TOKENS)
    monkeypatch.setattr(settings, "default_temperature", SETTINGS_TEMPERATURE)


class TestProviderConfigReachesTheRequest:
    @pytest.mark.asyncio
    async def test_openai(self, fake_openai: FakeOpenAI) -> None:
        nlp = _client(ProviderConfig(provider="openai", api_key="sk-test", max_tokens=CONFIGURED_MAX_TOKENS))

        await nlp.ask(QUESTION)

        assert fake_openai.requests[-1]["body"]["max_completion_tokens"] == CONFIGURED_MAX_TOKENS

    @pytest.mark.asyncio
    async def test_openai_sampling_model_gets_the_temperature(self, fake_openai: FakeOpenAI) -> None:
        nlp = _client(
            ProviderConfig(provider="openai", api_key="sk-test", model="gpt-4", temperature=CONFIGURED_TEMPERATURE)
        )

        await nlp.ask(QUESTION)

        assert fake_openai.requests[-1]["body"]["temperature"] == CONFIGURED_TEMPERATURE

    @pytest.mark.asyncio
    async def test_openai_compatible_endpoint(self, fake_openai: FakeOpenAI) -> None:
        nlp = _client(_configured_local_model(fake_openai.base_url))

        await nlp.ask(QUESTION)

        body = fake_openai.requests[-1]["body"]
        assert body["max_tokens"] == CONFIGURED_MAX_TOKENS
        assert body["temperature"] == CONFIGURED_TEMPERATURE

    @pytest.mark.asyncio
    async def test_anthropic(self, fake_anthropic: FakeAnthropic) -> None:
        nlp = _client(ProviderConfig(provider="anthropic", api_key="sk-test", max_tokens=CONFIGURED_MAX_TOKENS))

        await nlp.ask(QUESTION)

        assert fake_anthropic.requests[-1]["body"]["max_tokens"] == CONFIGURED_MAX_TOKENS

    @pytest.mark.asyncio
    async def test_gemini(self, fake_gemini: FakeGemini) -> None:
        nlp = _client(ProviderConfig(provider="gemini", api_key="test-key", max_tokens=CONFIGURED_MAX_TOKENS))

        await nlp.ask(QUESTION)

        assert fake_gemini.last()["body"]["generationConfig"]["maxOutputTokens"] == CONFIGURED_MAX_TOKENS


class TestPrecedence:
    """The question, then the provider's configuration, then Settings."""

    @pytest.mark.asyncio
    async def test_a_value_given_for_the_question_wins(self, fake_openai: FakeOpenAI) -> None:
        service = _service(create_ai_provider(_configured_local_model(fake_openai.base_url)))

        await service.generate_sql(
            QUESTION, DatabaseType.POSTGRES, max_tokens=QUESTION_MAX_TOKENS, temperature=QUESTION_TEMPERATURE
        )

        body = fake_openai.requests[-1]["body"]
        assert body["max_tokens"] == QUESTION_MAX_TOKENS
        assert body["temperature"] == QUESTION_TEMPERATURE

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("settings_values")
    async def test_the_configured_value_wins_over_settings(self, fake_openai: FakeOpenAI) -> None:
        nlp = _client(_configured_local_model(fake_openai.base_url))

        await nlp.ask(QUESTION)

        body = fake_openai.requests[-1]["body"]
        assert body["max_tokens"] == CONFIGURED_MAX_TOKENS
        assert body["temperature"] == CONFIGURED_TEMPERATURE

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("settings_values")
    async def test_settings_decide_when_nothing_was_configured(self, fake_openai: FakeOpenAI) -> None:
        """NLP2SQL_MAX_TOKENS and NLP2SQL_TEMPERATURE keep working: the adapter's own default does not hide them."""
        nlp = _client(_local_model(fake_openai.base_url))

        await nlp.ask(QUESTION)

        body = fake_openai.requests[-1]["body"]
        assert body["max_tokens"] == SETTINGS_MAX_TOKENS
        assert body["temperature"] == SETTINGS_TEMPERATURE

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("settings_values")
    async def test_each_value_is_resolved_on_its_own(self, fake_openai: FakeOpenAI) -> None:
        nlp = _client(_local_model(fake_openai.base_url, max_tokens=CONFIGURED_MAX_TOKENS))

        await nlp.ask(QUESTION)

        body = fake_openai.requests[-1]["body"]
        assert body["max_tokens"] == CONFIGURED_MAX_TOKENS
        assert body["temperature"] == SETTINGS_TEMPERATURE

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("settings_values")
    async def test_a_provider_without_values_of_its_own_gets_settings(self, mock_ai_provider: AIProviderPort) -> None:
        """A provider written before the two properties existed inherits None for both."""
        mock_ai_provider.generate_query = AsyncMock(wraps=mock_ai_provider.generate_query)
        assert mock_ai_provider.default_max_tokens is None
        assert mock_ai_provider.default_temperature is None

        await _service(mock_ai_provider).generate_sql(QUESTION, DatabaseType.POSTGRES)

        context = mock_ai_provider.generate_query.await_args.args[0]
        assert context.max_tokens == SETTINGS_MAX_TOKENS
        assert context.temperature == SETTINGS_TEMPERATURE


class TestWhatTheAdaptersReport:
    @pytest.mark.parametrize("adapter_class", ADAPTERS)
    def test_the_configured_values(self, adapter_class: type) -> None:
        adapter = adapter_class(
            api_key="test-key", max_tokens=CONFIGURED_MAX_TOKENS, temperature=CONFIGURED_TEMPERATURE
        )

        assert adapter.default_max_tokens == CONFIGURED_MAX_TOKENS
        assert adapter.default_temperature == CONFIGURED_TEMPERATURE

    @pytest.mark.parametrize("adapter_class", ADAPTERS)
    def test_nothing_when_the_defaults_were_taken(self, adapter_class: type) -> None:
        adapter = adapter_class(api_key="test-key")

        assert adapter.default_max_tokens is None
        assert adapter.default_temperature is None
        # The attributes keep the adapter's defaults, as before
        assert adapter.max_tokens == adapter_class.DEFAULT_MAX_TOKENS
        assert adapter.temperature == adapter_class.DEFAULT_TEMPERATURE


class TestWhereTheValuesCameFrom:
    """``_generation_parameters()`` resolves both values once and says where each came from.

    ``generate_sql`` asks with what it returns, and ``nlp2sql --verbose query`` prints it.
    """

    @pytest.mark.usefixtures("settings_values")
    def test_settings(self, mock_ai_provider: AIProviderPort) -> None:
        parameters = _service(mock_ai_provider)._generation_parameters()

        assert parameters == GenerationParameters(SETTINGS_MAX_TOKENS, SETTINGS_TEMPERATURE, "settings", "settings")

    @pytest.mark.usefixtures("settings_values")
    def test_the_provider(self) -> None:
        provider = create_ai_provider(
            ProviderConfig(
                provider="openai",
                api_key="sk-test",
                max_tokens=CONFIGURED_MAX_TOKENS,
                temperature=CONFIGURED_TEMPERATURE,
            )
        )

        parameters = _service(provider)._generation_parameters()

        assert parameters == GenerationParameters(CONFIGURED_MAX_TOKENS, CONFIGURED_TEMPERATURE, "provider", "provider")

    @pytest.mark.usefixtures("settings_values")
    def test_the_question(self) -> None:
        provider = create_ai_provider(ProviderConfig(provider="openai", api_key="sk-test", max_tokens=4000))

        parameters = _service(provider)._generation_parameters(QUESTION_MAX_TOKENS, QUESTION_TEMPERATURE)

        assert parameters == GenerationParameters(QUESTION_MAX_TOKENS, QUESTION_TEMPERATURE, "question", "question")

    @pytest.mark.usefixtures("settings_values")
    def test_a_temperature_of_zero_is_given_and_max_tokens_zero_is_not(self) -> None:
        provider = create_ai_provider(
            ProviderConfig(provider="openai", api_key="sk-test", max_tokens=0, temperature=0.0)
        )

        parameters = _service(provider)._generation_parameters()

        assert parameters == GenerationParameters(SETTINGS_MAX_TOKENS, 0.0, "settings", "provider")
