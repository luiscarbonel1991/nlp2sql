"""What `nlp2sql query` prints on stdout about the validation of the generated SQL."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from nlp2sql.cli import cli
from nlp2sql.ports.ai_provider import QueryResponse
from nlp2sql.services.query_service import QueryGenerationService

PASSED = "[OK] SQL validation: Passed"
NOT_EXECUTED = "[INFO] SQL not executed"
NOT_EXECUTED_WITH_HINT = "[INFO] SQL not executed (use --validate to run it)"
VALID = {"is_valid": True, "errors": [], "warnings": []}


def _query_output(validation: dict, metadata: dict | None = None, options: tuple[str, ...] = ()) -> str:
    fake_service = MagicMock()
    fake_service.generate_sql = AsyncMock(
        return_value={
            "sql": "SELECT total FROM users",
            "confidence": 0.9,
            "tokens_used": 42,
            "validation": validation,
            "metadata": {} if metadata is None else metadata,
        }
    )
    with patch("nlp2sql.cli.create_and_initialize_service", new_callable=AsyncMock, return_value=fake_service):
        result = CliRunner().invoke(
            cli,
            [
                "query",
                "--database-url",
                "postgresql://user:pass@localhost:5432/db",
                "--question",
                "What is the total per user?",
                "--api-key",
                "test-key",
                *options,
            ],
        )
    assert result.exit_code == 0, result.output
    # result.output mixes stdout and stderr; the verdict and the not-executed line belong on stdout
    assert NOT_EXECUTED not in result.stderr, result.stderr
    return result.stdout


def _execution(enabled: bool, success: bool | None) -> dict:
    return {"execution_validation": {"enabled": enabled, "success": success}}


def _not_executed_lines(output: str) -> list[str]:
    return [line for line in output.splitlines() if line.startswith(NOT_EXECUTED)]


def _line_after(output: str, prefix: str) -> str:
    lines = output.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith(prefix))
    return lines[index + 1]


def test_a_valid_query_passes() -> None:
    output = _query_output(VALID)

    assert PASSED in output


def test_an_invalid_query_shows_its_errors() -> None:
    output = _query_output({"is_valid": False, "errors": ["Unknown column: users.total"], "warnings": []})

    assert PASSED not in output
    assert "Unknown column: users.total" in output


REASON = "The schema has no weather data."


def _service_answering(sql: str) -> QueryGenerationService:
    """A real query service whose model answers ``sql`` with REASON as its explanation."""
    ai_provider = MagicMock()
    ai_provider.default_max_tokens = None
    ai_provider.default_temperature = None
    ai_provider.generate_query = AsyncMock(
        return_value=QueryResponse(sql=sql, explanation=REASON, confidence=0.0, tokens_used=2, provider="openai")
    )
    service = QueryGenerationService(ai_provider=ai_provider, schema_repository=MagicMock())
    service.schema_manager = MagicMock()
    service.schema_manager.find_relevant_tables = AsyncMock(return_value=[("users", 0.9)])
    service.schema_manager.get_optimal_schema_context = AsyncMock(return_value="Table: users\nColumns:\n  - id integer")
    service.execution_port = MagicMock()
    service.execution_port.execute_readonly = AsyncMock(side_effect=AssertionError("executed"))
    return service


@pytest.mark.parametrize("options", [[], ["--validate"], ["--repair"]], ids=["generate", "validate", "repair"])
def test_the_reason_of_an_answer_with_no_sql_is_printed_without_explain(options: list[str]) -> None:
    service = _service_answering("")
    with patch("nlp2sql.cli.create_and_initialize_service", new_callable=AsyncMock, return_value=service):
        result = CliRunner().invoke(
            cli,
            [
                "query",
                "--database-url",
                "postgresql://user:pass@localhost:5432/db",
                "--question",
                "What was the weather in Madrid yesterday?",
                "--api-key",
                "test-key",
                *options,
            ],
        )

    assert result.exit_code == 0, result.output
    assert f"No query: the model did not write SQL for this question: {REASON}" in result.output
    assert "Not a read-only query" not in result.output
    assert "Hint: Explanation" not in result.output
    service.ai_provider.generate_query.assert_awaited_once()
    service.execution_port.execute_readonly.assert_not_awaited()


CHANGE_WARNING = (
    'The question asks to change data ("delete"). nlp2sql only runs read-only queries, so nothing was changed.'
)


def _lines(output: str) -> list[str]:
    return output.splitlines()


def test_the_change_request_warning_follows_passed() -> None:
    output = _query_output(
        {"is_valid": True, "errors": [], "warnings": [CHANGE_WARNING], "change_request_warning": CHANGE_WARNING}
    )

    lines = _lines(output)
    passed = lines.index("[OK] SQL validation: Passed")
    assert lines[passed + 1] == f"[WARNING] {CHANGE_WARNING}"


def test_the_change_request_warning_follows_the_errors() -> None:
    output = _query_output(
        {
            "is_valid": False,
            "errors": ["Not a read-only query: Only SELECT, WITH, or EXPLAIN queries are allowed"],
            "warnings": [CHANGE_WARNING],
            "change_request_warning": CHANGE_WARNING,
        }
    )

    lines = _lines(output)
    issues = next(index for index, line in enumerate(lines) if line.startswith("[WARNING] SQL validation issues:"))
    assert lines[issues + 1] == f"[WARNING] {CHANGE_WARNING}"


def test_other_warnings_are_still_not_printed() -> None:
    output = _query_output(
        {"is_valid": True, "errors": [], "warnings": ["Prefer GETDATE() or CURRENT_DATE in Redshift."]}
    )

    assert "[WARNING]" not in output
    assert "GETDATE" not in output


@pytest.mark.parametrize("options", [[], ["--validate"]], ids=["generate", "validate"])
def test_a_select_for_a_question_that_asks_to_delete_passes_with_the_warning(options: list[str]) -> None:
    service = _service_answering("SELECT id FROM users WHERE id = 1")
    service.execution_port.execute_readonly = AsyncMock(return_value={"row_count": 1, "execution_time_ms": 1.0})
    with patch("nlp2sql.cli.create_and_initialize_service", new_callable=AsyncMock, return_value=service):
        result = CliRunner().invoke(
            cli,
            [
                "query",
                "--database-url",
                "postgresql://user:pass@localhost:5432/db",
                "--question",
                "Delete user 1",
                "--api-key",
                "test-key",
                *options,
            ],
        )

    assert result.exit_code == 0, result.output
    lines = _lines(result.output)
    passed = lines.index("[OK] SQL validation: Passed")
    assert lines[passed + 1] == f"[WARNING] {CHANGE_WARNING}"


def test_a_result_without_execution_metadata_was_not_executed() -> None:
    output = _query_output(VALID, metadata={})

    assert PASSED in output.splitlines()
    assert _line_after(output, PASSED) == NOT_EXECUTED_WITH_HINT


def test_generate_only_says_the_sql_was_not_executed() -> None:
    output = _query_output(VALID, metadata=_execution(enabled=False, success=None))

    assert PASSED in output.splitlines()
    assert _line_after(output, PASSED) == NOT_EXECUTED_WITH_HINT


def test_an_answer_stopped_before_execution_was_not_executed() -> None:
    output = _query_output(VALID, metadata=_execution(enabled=True, success=None), options=("--validate",))

    assert _line_after(output, PASSED) == NOT_EXECUTED


def test_the_hint_is_left_out_with_repair() -> None:
    output = _query_output(VALID, metadata=_execution(enabled=True, success=None), options=("--repair",))

    assert _not_executed_lines(output) == [NOT_EXECUTED]


def test_an_invalid_query_that_did_not_run_says_so_after_the_warning() -> None:
    validation = {"is_valid": False, "errors": ["Only SELECT queries are allowed"], "warnings": []}

    output = _query_output(validation, metadata=_execution(enabled=False, success=None))

    assert _line_after(output, "[WARNING] SQL validation issues:") == NOT_EXECUTED_WITH_HINT


def test_an_executed_query_has_no_not_executed_line() -> None:
    output = _query_output(VALID, metadata=_execution(enabled=True, success=True), options=("--validate",))

    assert PASSED in output.splitlines()
    assert _not_executed_lines(output) == []


def test_a_failed_execution_has_no_not_executed_line() -> None:
    validation = {
        "is_valid": False,
        "errors": ['Execution failed: column "nope" does not exist'],
        "warnings": [],
    }

    output = _query_output(validation, metadata=_execution(enabled=True, success=False), options=("--validate",))

    assert 'column "nope" does not exist' in output
    assert _not_executed_lines(output) == []


def test_an_answer_with_no_sql_has_no_hint_to_run_it() -> None:
    """There is nothing to run: --validate would print the same line."""
    validation = {
        "is_valid": False,
        "errors": [f"No query: the model did not write SQL for this question: {REASON}"],
        "warnings": [],
        "no_query_reason": REASON,
    }

    output = _query_output(validation, metadata=_execution(enabled=False, success=None))

    assert _line_after(output, "[WARNING] SQL validation issues:") == NOT_EXECUTED


@pytest.mark.parametrize("options", [[], ["--validate"], ["--repair"]], ids=["generate", "validate", "repair"])
def test_the_service_answer_with_no_sql_is_not_executed_and_has_no_hint(options: list[str]) -> None:
    service = _service_answering("")
    with patch("nlp2sql.cli.create_and_initialize_service", new_callable=AsyncMock, return_value=service):
        result = CliRunner().invoke(
            cli,
            [
                "query",
                "--database-url",
                "postgresql://user:pass@localhost:5432/db",
                "--question",
                "What was the weather in Madrid yesterday?",
                "--api-key",
                "test-key",
                *options,
            ],
        )

    assert result.exit_code == 0, result.output
    assert _line_after(result.stdout, "[WARNING] SQL validation issues:") == NOT_EXECUTED
    assert _not_executed_lines(result.stdout) == [NOT_EXECUTED]
    service.execution_port.execute_readonly.assert_not_awaited()


def test_the_not_executed_line_follows_the_change_request_warning_after_passed() -> None:
    validation = {**VALID, "warnings": [CHANGE_WARNING], "change_request_warning": CHANGE_WARNING}

    output = _query_output(validation, metadata=_execution(enabled=False, success=None))

    lines = output.splitlines()
    passed = lines.index(PASSED)
    assert lines[passed + 1 : passed + 3] == [f"[WARNING] {CHANGE_WARNING}", NOT_EXECUTED_WITH_HINT]


def test_the_not_executed_line_follows_the_change_request_warning_after_the_issues() -> None:
    validation = {
        "is_valid": False,
        "errors": ["Not a read-only query: Only SELECT, WITH, or EXPLAIN queries are allowed"],
        "warnings": [CHANGE_WARNING],
        "change_request_warning": CHANGE_WARNING,
    }

    output = _query_output(validation, metadata=_execution(enabled=False, success=None))

    lines = output.splitlines()
    issues = next(index for index, line in enumerate(lines) if line.startswith("[WARNING] SQL validation issues:"))
    assert lines[issues + 1 : issues + 3] == [f"[WARNING] {CHANGE_WARNING}", NOT_EXECUTED_WITH_HINT]


@pytest.mark.parametrize(
    ("sql", "verdict", "not_executed"),
    [
        ("SELECT id FROM users WHERE id = 1", PASSED, NOT_EXECUTED_WITH_HINT),
        ("", "[WARNING] SQL validation issues:", NOT_EXECUTED),
    ],
    ids=["select", "no-sql"],
)
def test_the_service_order_is_verdict_change_request_warning_then_not_executed(
    sql: str, verdict: str, not_executed: str
) -> None:
    service = _service_answering(sql)
    with patch("nlp2sql.cli.create_and_initialize_service", new_callable=AsyncMock, return_value=service):
        result = CliRunner().invoke(
            cli,
            [
                "query",
                "--database-url",
                "postgresql://user:pass@localhost:5432/db",
                "--question",
                "Delete user 1",
                "--api-key",
                "test-key",
            ],
        )

    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith(verdict))
    assert lines[index + 1 : index + 3] == [f"[WARNING] {CHANGE_WARNING}", not_executed]
