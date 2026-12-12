"""`nlp2sql query` asks with the max_tokens and temperature that `ask()` would (#125).

Before, `--max-tokens` defaulted to 1000 and `--temperature` to 0.1, and both were given with
every question, so `NLP2SQL_MAX_TOKENS` (2000) and `NLP2SQL_TEMPERATURE` did not change the
command. Gemini's thinking tokens count against that budget: 7 of 99 Gemini answers were cut
at 1000, none of 99 at 2000. Now an option the user gives wins, and without it the command
takes the variables. The `--model` help named models that are not the defaults.

``check_gemini_request`` and ``check_endpoint_request`` run the command against PostgreSQL,
MySQL and MariaDB, with the fake APIs of ``tests/fakes``, in `test_cli_against_postgres.py`
and `test_cli_against_mysql_servers.py`.
"""

import sys
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import click
import pytest
from click.testing import CliRunner, Result
from fakes.fake_gemini import FakeGemini
from fakes.fake_openai import FakeOpenAI

from nlp2sql import ProviderConfig, create_ai_provider
from nlp2sql.cli import cli
from nlp2sql.services.query_service import QueryGenerationService

QUESTION = "How many users are there?"
LOCAL_MODEL = "llama3.2"

ENVIRONMENT = {"NLP2SQL_MAX_TOKENS": "3000", "NLP2SQL_TEMPERATURE": "0.4"}
OPTIONS = ["--max-tokens", "1000", "--temperature", "0.1"]

# Each case: the environment, the options, then the max_tokens and temperature the request
# carries. The options are given with the variables set, so the case shows that they win.
CASES: dict[str, tuple[dict[str, str], list[str], int, float]] = {
    "defaults": ({}, [], 2000, 0.1),
    "environment": (ENVIRONMENT, [], 3000, 0.4),
    "options": (ENVIRONMENT, OPTIONS, 1000, 0.1),
}

SetEnvironment = Callable[..., None]


def run_query(database_url: str, *args: str) -> Result:
    """``nlp2sql query`` in this process, without local embeddings (no model is downloaded)."""
    with patch.dict(sys.modules, {"sentence_transformers": None}):
        return CliRunner().invoke(cli, ["query", "--database-url", database_url, "--question", QUESTION, *args])


def check_gemini_request(
    database_url: str, fake_gemini: FakeGemini, set_environment: SetEnvironment, case: str
) -> None:
    """`query --provider gemini` against a database: the budget its request to the fake API carries."""
    variables, options, max_tokens, _ = CASES[case]
    set_environment(variables)

    result = run_query(database_url, "--provider", "gemini", "--api-key", "test-key", *options)

    # The exit code first: a command that fails before asking leaves no request to read
    assert result.exit_code == 0, result.output
    assert fake_gemini.sql in result.stdout
    generation_config = fake_gemini.last()["body"]["generationConfig"]
    assert generation_config["maxOutputTokens"] == max_tokens
    # Gemini is never sent a temperature: Gemini 3.6 and later ignore it
    assert "temperature" not in generation_config


def check_endpoint_request(database_url: str, endpoint: FakeOpenAI, set_environment: SetEnvironment, case: str) -> None:
    """`query --base-url` with an open model: the max_tokens and temperature its request carries."""
    variables, options, max_tokens, temperature = CASES[case]
    set_environment(variables)

    result = run_query(database_url, "--base-url", endpoint.base_url, "--model", LOCAL_MODEL, *options)

    assert result.exit_code == 0, result.output
    assert endpoint.sql in result.stdout
    body = endpoint.requests[-1]["body"]
    assert (body["max_tokens"], body["temperature"]) == (max_tokens, temperature)


# Without a database: what the command builds, and what it prints with --verbose

DB_URL = "postgresql://user:pass@localhost:5432/db"
RESULT = {"sql": "SELECT COUNT(*) FROM users", "confidence": 0.9, "tokens_used": 42, "metadata": {}}


def _query_without_database(*args: str, verbose: bool = False) -> tuple[Result, ProviderConfig, dict[str, Any]]:
    """Run `query` with the real provider and a service without a database or LLM call.

    Returns the result, the ProviderConfig the command built, and what it passed to generate_sql.
    """
    services: list[QueryGenerationService] = []

    def build(provider_config: ProviderConfig, **_: object) -> QueryGenerationService:
        service = QueryGenerationService(ai_provider=create_ai_provider(provider_config), schema_repository=MagicMock())
        service.generate_sql = AsyncMock(return_value=RESULT)
        services.append(service)
        return service

    command = ["--verbose"] if verbose else []
    command += ["query", "--database-url", DB_URL, "--question", QUESTION, *args]
    with (
        patch("nlp2sql.cli.create_and_initialize_service", new_callable=AsyncMock, side_effect=build) as factory,
        patch("nlp2sql.cli.create_example_store_from_payload", new_callable=AsyncMock, return_value=None),
    ):
        result = CliRunner().invoke(cli, command)
    assert result.exit_code == 0, result.output
    return result, factory.await_args.kwargs["provider_config"], services[0].generate_sql.await_args.kwargs


def _verbose_lines(result: Result) -> list[str]:
    return [line for line in result.stdout.splitlines() if line.startswith(("🌡️", "📏"))]


@pytest.mark.usefixtures("generation_environment")
class TestWhatTheCommandConfigures:
    def test_without_options_the_settings_decide(self) -> None:
        _, config, generate_kwargs = _query_without_database("--api-key", "sk-test")

        assert (config.max_tokens, config.temperature) == (None, None)
        # Like ask(): the question gives no value of its own
        assert generate_kwargs.get("max_tokens") is None
        assert generate_kwargs.get("temperature") is None

    def test_the_options_go_to_the_provider_config(self) -> None:
        _, config, _ = _query_without_database("--api-key", "sk-test", *OPTIONS)

        assert (config.max_tokens, config.temperature) == (1000, 0.1)


class TestVerboseLines:
    """--verbose prints the values the question is asked with, and where each came from."""

    @pytest.mark.usefixtures("generation_environment")
    @pytest.mark.parametrize("provider", ["openai", "gemini"])
    def test_the_defaults(self, provider: str) -> None:
        result, _, _ = _query_without_database("--provider", provider, "--api-key", "test-key", verbose=True)

        assert _verbose_lines(result) == ["🌡️  Temperature: 0.1 (default)", "📏 Max tokens: 2000 (default)"]

    def test_the_variables(self, generation_environment: SetEnvironment) -> None:
        generation_environment(ENVIRONMENT)

        result, _, _ = _query_without_database("--api-key", "sk-test", verbose=True)

        assert _verbose_lines(result) == [
            "🌡️  Temperature: 0.4 (NLP2SQL_TEMPERATURE)",
            "📏 Max tokens: 3000 (NLP2SQL_MAX_TOKENS)",
        ]

    def test_the_options_win(self, generation_environment: SetEnvironment) -> None:
        generation_environment(ENVIRONMENT)

        result, _, _ = _query_without_database("--api-key", "sk-test", *OPTIONS, verbose=True)

        assert _verbose_lines(result) == ["🌡️  Temperature: 0.1 (--temperature)", "📏 Max tokens: 1000 (--max-tokens)"]

    def test_each_value_is_resolved_on_its_own(self, generation_environment: SetEnvironment) -> None:
        generation_environment({"NLP2SQL_TEMPERATURE": "0.0"})

        result, _, _ = _query_without_database("--api-key", "sk-test", "--max-tokens", "4000", verbose=True)

        assert _verbose_lines(result) == [
            "🌡️  Temperature: 0.0 (NLP2SQL_TEMPERATURE)",
            "📏 Max tokens: 4000 (--max-tokens)",
        ]


def _commands(group: click.Group, path: tuple[str, ...] = ()) -> dict[str, click.Command]:
    commands: dict[str, click.Command] = {}
    for name, command in group.commands.items():
        commands[" ".join((*path, name))] = command
        if isinstance(command, click.Group):
            commands.update(_commands(command, (*path, name)))
    return commands


def test_the_model_help_names_the_default_models() -> None:
    """Every --model help that speaks of a default names the models of ProviderConfig.DEFAULT_MODELS."""
    helps = {
        name: option.help
        for name, command in _commands(cli).items()
        for option in command.params
        if "--model" in option.opts and "default" in (getattr(option, "help", None) or "")
    }

    assert "query" in helps
    for name, text in helps.items():
        for provider, model in ProviderConfig.DEFAULT_MODELS.items():
            assert f"{model} for {provider}" in text, (name, text)


def test_the_help_names_the_variables_of_the_defaults() -> None:
    result = CliRunner().invoke(cli, ["query", "--help"])

    help_text = " ".join(result.stdout.split())
    assert "NLP2SQL_MAX_TOKENS, else 2000" in help_text
    assert "NLP2SQL_TEMPERATURE, else 0.1" in help_text
