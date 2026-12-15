"""`nlp2sql benchmark`: what it counts, times and ranks.

Offline: `create_and_initialize_service` is patched with services whose `generate_sql` answers
from a script, and a fake clock, moved by those answers, times the calls.
"""

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import click
import pytest
from click.testing import CliRunner, Result

from nlp2sql import ProviderConfig
from nlp2sql.cli import ENDPOINT_KEY, cli
from nlp2sql.exceptions import QueryGenerationException

DB_URL = "postgresql://user:pass@localhost:5432/db"
ENDPOINT_URL = "http://127.0.0.1:8795/v1"
READ_ONLY_ERROR = "Not a read-only query: Only SELECT, WITH, or EXPLAIN queries are allowed"
TABLE_ERROR = "Expected one of the canonical tables ['daily_channel_metrics'], but SQL used ['stores']."
FILTER_ERROR = "SQL is missing required business filters: s.code = 'na_flagship'."
CONNECTION_ERROR = "SQL generation failed: OpenAI query generation failed: Connection error."
VALID_TOKENS = 100
NOT_VALID_TOKENS = 120

# The keys --output-file had before the outcomes were counted, in their order
OLD_KEYS = ["total_time", "total_tokens", "successful_queries", "failed_queries", "avg_confidence", "confidences"]

Step = tuple[float, dict[str, Any] | Exception]


def valid(confidence: object = 0.5, tokens: int = VALID_TOKENS) -> dict[str, Any]:
    return {
        "sql": "SELECT COUNT(*) FROM stores",
        "confidence": confidence,
        "tokens_used": tokens,
        "validation": {"is_valid": True, "errors": [], "warnings": []},
    }


def not_valid(
    confidence: object = 0.99,
    tokens: int = NOT_VALID_TOKENS,
    errors: tuple[str, ...] = (READ_ONLY_ERROR, "a second error"),
) -> dict[str, Any]:
    return {
        "sql": "DELETE FROM orders",
        "confidence": confidence,
        "tokens_used": tokens,
        "validation": {"is_valid": False, "errors": list(errors), "warnings": []},
    }


def failure() -> QueryGenerationException:
    return QueryGenerationException(CONNECTION_ERROR)


class Clock:
    """`time.perf_counter` for the CLI, and `time.time`, which it timed with before.

    It moves only when a scripted call takes time.
    """

    def __init__(self) -> None:
        self.now = 100.0

    def perf_counter(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def no_provider_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_var in ProviderConfig.API_KEY_ENV_VARS.values():
        monkeypatch.delenv(env_var, raising=False)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr("nlp2sql.cli.time", SimpleNamespace(perf_counter=fake.perf_counter, time=fake.perf_counter))
    return fake


@pytest.fixture
def questions(tmp_path: Path) -> Path:
    path = tmp_path / "questions.txt"
    path.write_text("How many stores are there?\nList the products\nDelete the orders\n")
    return path


def scripted_service(clock: Clock, *steps: Step) -> MagicMock:
    """A service whose generate_sql takes each step's seconds, then returns or raises its answer."""
    remaining = iter(steps)

    async def generate_sql(**_arguments: object) -> dict[str, Any]:
        seconds, answer = next(remaining)
        clock.now += seconds
        if isinstance(answer, Exception):
            raise answer
        return answer

    service = MagicMock()
    service.generate_sql = AsyncMock(side_effect=generate_sql)
    return service


def target_key(config: ProviderConfig) -> str:
    return ENDPOINT_KEY if config.base_url else config.provider


def run_benchmark(
    services: dict[str, MagicMock | Exception], questions: Path, *args: str, verbose: bool = False
) -> Result:
    """Run benchmark with the service of each target, or the error that building it raises."""

    def create_service(*, provider_config: ProviderConfig, **_others: object) -> MagicMock:
        service = services[target_key(provider_config)]
        if isinstance(service, Exception):
            raise service
        return service

    with patch("nlp2sql.cli.create_and_initialize_service", new_callable=AsyncMock, side_effect=create_service):
        return CliRunner().invoke(
            cli,
            [*(["-v"] if verbose else []), "benchmark", "--database-url", DB_URL, "--questions", str(questions),
             "--iterations", "1", "--embedding-provider", "none", *args],
        )  # fmt: skip


def printed_counts(output: str, label: str) -> dict[str, int]:
    """The three counts printed for a target."""
    block = output.split(f"AI: {label}:", 1)[1]
    return {
        "valid": int(re.search(r"Valid: (\d+) of", block).group(1)),
        "not_valid": int(re.search(r"Not valid: (\d+)", block).group(1)),
        "failed": int(re.search(r"Failed: (\d+)", block).group(1)),
    }


class TestOutcomes:
    def test_each_call_is_valid_not_valid_or_failed(self, clock: Clock, questions: Path) -> None:
        service = scripted_service(clock, (1.0, valid()), (2.0, not_valid()), (6.0, failure()))

        result = run_benchmark({ENDPOINT_KEY: service}, questions, "--base-url", ENDPOINT_URL)

        assert result.exit_code == 0, result.output
        assert printed_counts(result.output, "OpenAI-compatible endpoint") == {"valid": 1, "not_valid": 1, "failed": 1}
        assert "   Valid: 1 of 3 (33.3%)\n" in result.output
        assert f"   Not valid: 1 - first error: {READ_ONLY_ERROR}\n" in result.output
        assert "a second error" not in result.output
        assert "   Failed: 1\n" in result.output
        assert "A valid answer passed the checks; the SQL is not executed." in result.output
        # (1 + 2 + 6) / 3: the failed call counts too
        assert "Avg response time: 3.00s (all 3 calls)" in result.output
        assert "Success rate" not in result.output

    def test_the_tokens_and_confidence_are_those_of_the_answers_that_came_back(
        self, clock: Clock, questions: Path
    ) -> None:
        service = scripted_service(clock, (1.0, valid(0.5)), (1.0, not_valid(0.9)), (1.0, failure()))

        result = run_benchmark({ENDPOINT_KEY: service}, questions, "--base-url", ENDPOINT_URL)

        assert "Avg confidence: 0.70" in result.output
        assert "Total tokens: 220" in result.output

    def test_verbose_gives_each_answer_its_outcome_and_first_error(self, clock: Clock, questions: Path) -> None:
        service = scripted_service(clock, (1.0, valid()), (2.0, not_valid()), (6.0, failure()))

        result = run_benchmark({ENDPOINT_KEY: service}, questions, "--base-url", ENDPOINT_URL, verbose=True)

        assert "   [OK] 'How many stores are there?' - valid - 1.00s\n" in result.output
        assert f"   [WARNING] 'List the products' - not valid - 2.00s - {READ_ONLY_ERROR}\n" in result.output
        assert f"   [ERROR] 'Delete the orders' - failed - 6.00s - {CONNECTION_ERROR}\n" in result.output

    def test_the_first_error_is_that_of_the_first_not_valid_answer(self, clock: Clock, questions: Path) -> None:
        service = scripted_service(
            clock,
            (1.0, not_valid(errors=(READ_ONLY_ERROR,))),
            (1.0, not_valid(errors=(TABLE_ERROR, FILTER_ERROR))),
            (1.0, not_valid(errors=(FILTER_ERROR,))),
        )

        result = run_benchmark({ENDPOINT_KEY: service}, questions, "--base-url", ENDPOINT_URL)

        assert result.exit_code == 0, result.output
        assert f"   Not valid: 3 - first error: {READ_ONLY_ERROR}\n" in result.output
        assert TABLE_ERROR not in result.output
        assert FILTER_ERROR not in result.output

    def test_an_answer_without_a_validation_result_is_not_valid(self, clock: Clock, questions: Path) -> None:
        answer = {"sql": "SELECT 1", "confidence": 0.8, "tokens_used": 10}
        service = scripted_service(clock, *[(1.0, answer)] * 3)

        result = run_benchmark({ENDPOINT_KEY: service}, questions, "--base-url", ENDPOINT_URL)

        assert printed_counts(result.output, "OpenAI-compatible endpoint") == {"valid": 0, "not_valid": 3, "failed": 0}
        assert "   Not valid: 3\n" in result.output


class TestCompletedLine:
    def test_a_target_with_a_valid_answer_completed(self, clock: Clock, questions: Path) -> None:
        service = scripted_service(clock, (1.0, not_valid()), (1.0, valid()), (1.0, failure()))

        result = run_benchmark({ENDPOINT_KEY: service}, questions, "--base-url", ENDPOINT_URL)

        assert "   [OK] OpenAI-compatible endpoint completed\n" in result.output

    def test_a_target_whose_every_call_failed_did_not_complete(self, clock: Clock, questions: Path) -> None:
        service = scripted_service(clock, *[(5.0, failure())] * 3)

        result = run_benchmark({ENDPOINT_KEY: service}, questions, "--base-url", ENDPOINT_URL)

        assert result.exit_code == 0, result.output
        assert "completed" not in result.output
        assert "[OK]" not in result.output
        assert "   [ERROR] OpenAI-compatible endpoint: every call failed\n" in result.output
        assert printed_counts(result.output, "OpenAI-compatible endpoint") == {"valid": 0, "not_valid": 0, "failed": 3}
        assert "Avg response time: 5.00s (all 3 calls)" in result.output

    def test_a_target_with_no_valid_answer_is_not_ok(self, clock: Clock, questions: Path) -> None:
        service = scripted_service(clock, (1.0, not_valid()), (1.0, not_valid()), (1.0, failure()))

        result = run_benchmark({ENDPOINT_KEY: service}, questions, "--base-url", ENDPOINT_URL)

        assert "[OK] OpenAI-compatible endpoint completed" not in result.output
        assert "   [WARNING] OpenAI-compatible endpoint completed with no valid answer\n" in result.output


class TestRanking:
    def test_one_target_has_no_best_performer(self, clock: Clock, questions: Path) -> None:
        service = scripted_service(clock, *[(1.0, valid())] * 3)

        result = run_benchmark({ENDPOINT_KEY: service}, questions, "--base-url", ENDPOINT_URL)

        assert result.exit_code == 0, result.output
        assert "   [OK] OpenAI-compatible endpoint completed\n" in result.output
        assert "[BEST]" not in result.output

    def test_the_ranking_follows_the_valid_answers_not_the_confidence(self, clock: Clock, questions: Path) -> None:
        services = {
            # Confident and never valid, and fast
            "openai": scripted_service(clock, *[(0.1, not_valid(confidence=0.99))] * 3),
            # Unsure, slow, and valid twice
            "anthropic": scripted_service(
                clock, (3.0, valid(confidence=0.5)), (3.0, valid(confidence=0.5)), (3.0, failure())
            ),
        }

        result = run_benchmark(services, questions, "--providers", "openai,anthropic")

        assert result.exit_code == 0, result.output
        assert "Avg confidence: 0.99" in result.output
        assert "\n[BEST] Best performer: Anthropic\n" in result.output

    def test_the_same_valid_answers_rank_by_average_time(self, clock: Clock, questions: Path) -> None:
        services = {
            "openai": scripted_service(clock, *[(2.0, valid(confidence=0.99))] * 3),
            "anthropic": scripted_service(clock, *[(1.0, valid(confidence=0.5))] * 3),
        }

        result = run_benchmark(services, questions, "--providers", "openai,anthropic")

        assert "\n[BEST] Best performer: Anthropic\n" in result.output

    def test_the_time_of_failed_calls_counts_in_the_ranking(self, clock: Clock, questions: Path) -> None:
        # Each target gives one valid answer; openai's failures take long, anthropic's not valid answers do not.
        # openai is the more confident and the faster on the answers that came back.
        services = {
            "openai": scripted_service(clock, (1.0, valid(confidence=0.99)), (30.0, failure()), (30.0, failure())),
            "anthropic": scripted_service(
                clock,
                (2.0, valid(confidence=0.1)),
                (2.0, not_valid(confidence=0.1)),
                (2.0, not_valid(confidence=0.1)),
            ),
        }

        result = run_benchmark(services, questions, "--providers", "openai,anthropic")

        assert result.exit_code == 0, result.output
        assert "\n[BEST] Best performer: Anthropic\n" in result.output

    def test_no_best_performer_without_a_valid_answer(self, clock: Clock, questions: Path) -> None:
        services = {
            "openai": scripted_service(clock, *[(1.0, not_valid())] * 3),
            "anthropic": scripted_service(clock, *[(1.0, failure())] * 3),
        }

        result = run_benchmark(services, questions, "--providers", "openai,anthropic")

        assert result.exit_code == 0, result.output
        assert "[BEST]" not in result.output

    def test_a_target_that_could_not_start_is_not_measured(self, clock: Clock, questions: Path) -> None:
        services: dict[str, MagicMock | Exception] = {
            "openai": scripted_service(clock, *[(1.0, valid())] * 3),
            "anthropic": QueryGenerationException("Service initialization failed: connection refused"),
        }

        result = run_benchmark(services, questions, "--providers", "openai,anthropic")

        # Only one target is measured, so there is no ranking
        assert result.exit_code == 0, result.output
        assert "   [ERROR] Anthropic failed: Service initialization failed: connection refused\n" in result.output
        assert "AI: Anthropic:" not in result.output
        assert "[BEST]" not in result.output


class TestConfidence:
    """The model writes the confidence in its answer: one that is not a number counts as 0."""

    @staticmethod
    def steps() -> list[Step]:
        return [(1.0, valid(confidence="high")), (1.0, valid(confidence="0.9")), (1.0, not_valid(confidence=[0.9]))]

    def test_a_confidence_that_is_not_a_number_counts_as_0(self, clock: Clock, questions: Path) -> None:
        services = {
            ENDPOINT_KEY: scripted_service(clock, *self.steps()),
            "anthropic": scripted_service(clock, *[(2.0, valid(confidence=0.5))] * 3),
        }

        result = run_benchmark(services, questions, "--providers", "anthropic", "--base-url", ENDPOINT_URL)

        assert result.exit_code == 0, result.output
        assert "   [OK] OpenAI-compatible endpoint completed\n" in result.output
        assert printed_counts(result.output, "OpenAI-compatible endpoint") == {"valid": 2, "not_valid": 1, "failed": 0}
        # ("high" -> 0, "0.9" -> 0.9, [0.9] -> 0) / 3
        endpoint_block = result.output.split("AI: OpenAI-compatible endpoint:", 1)[1].split("AI: ", 1)[0]
        assert "Avg confidence: 0.30" in endpoint_block
        # The other target's results are printed and ranked too
        assert printed_counts(result.output, "Anthropic") == {"valid": 3, "not_valid": 0, "failed": 0}
        assert "\n[BEST] Best performer: Anthropic\n" in result.output

    def test_the_output_file_has_the_confidence_as_a_number(
        self, clock: Clock, questions: Path, tmp_path: Path
    ) -> None:
        output = tmp_path / "results.json"

        result = run_benchmark(
            {ENDPOINT_KEY: scripted_service(clock, *self.steps())},
            questions,
            "--base-url",
            ENDPOINT_URL,
            "--output-file",
            str(output),
        )

        assert result.exit_code == 0, result.output
        entry = json.loads(output.read_text())[ENDPOINT_KEY]
        assert entry["confidences"] == [0.0, 0.9, 0.0]
        assert entry["avg_confidence"] == pytest.approx(0.3)
        assert entry["outcomes"] == {"valid": 2, "not_valid": 1, "failed": 0}


class TestUsageErrors:
    def test_a_missing_questions_file_is_a_usage_error(self, tmp_path: Path) -> None:
        result = run_benchmark({}, tmp_path / "missing.txt", "--base-url", ENDPOINT_URL)

        assert result.exit_code == click.UsageError.exit_code
        assert "missing.txt" in result.stderr
        assert "does not exist" in result.stderr
        assert "Provider Benchmark" not in result.stdout

    def test_a_directory_is_not_a_questions_file(self, tmp_path: Path) -> None:
        result = run_benchmark({}, tmp_path, "--base-url", ENDPOINT_URL)

        assert result.exit_code == click.UsageError.exit_code
        assert "is a directory" in result.stderr

    def test_no_target_is_a_usage_error(self, questions: Path) -> None:
        result = run_benchmark({}, questions)

        assert result.exit_code == click.UsageError.exit_code
        assert "No providers configured" in result.stderr
        assert "OPENAI_API_KEY" in result.stderr
        assert "Provider Benchmark" not in result.stdout


class TestOutputFile:
    @staticmethod
    def steps() -> list[Step]:
        return [(1.0, valid(0.5)), (2.0, not_valid(0.9)), (6.0, failure())]

    def test_the_old_keys_keep_their_meaning_and_the_counts_are_added(
        self, clock: Clock, questions: Path, tmp_path: Path
    ) -> None:
        output = tmp_path / "results.json"
        endpoint = ("--base-url", ENDPOINT_URL)

        printed = run_benchmark({ENDPOINT_KEY: scripted_service(clock, *self.steps())}, questions, *endpoint)
        written = run_benchmark(
            {ENDPOINT_KEY: scripted_service(clock, *self.steps())}, questions, *endpoint, "--output-file", str(output)
        )

        entry = json.loads(output.read_text())[ENDPOINT_KEY]
        assert written.exit_code == 0, written.output
        assert list(entry)[: len(OLD_KEYS)] == OLD_KEYS
        # successful_queries still counts every answer that came back, valid or not
        assert entry["successful_queries"] == entry["outcomes"]["valid"] + entry["outcomes"]["not_valid"]
        assert entry["failed_queries"] == entry["outcomes"]["failed"]
        # The time and tokens of the answers that came back
        assert entry["total_time"] == pytest.approx(3.0)
        assert entry["total_tokens"] == VALID_TOKENS + NOT_VALID_TOKENS
        assert entry["confidences"] == [0.5, 0.9]
        assert entry["avg_confidence"] == pytest.approx(0.7)
        # The new keys match what the same run prints without the option
        assert entry["outcomes"] == printed_counts(printed.output, "OpenAI-compatible endpoint")
        assert entry["outcomes"] == {"valid": 1, "not_valid": 1, "failed": 1}
        assert entry["total_time_all_calls"] == pytest.approx(9.0)
        assert "Avg response time: 3.00s (all 3 calls)" in printed.output
