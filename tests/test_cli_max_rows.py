"""`nlp2sql query --max-rows` and the lines it prints about the row cap (#160).

The option goes to generate_sql() as max_rows (``all`` as None); left out, the service takes
NLP2SQL_MAX_ROWS, else 1000. After a run, query prints the SQL that ran when nlp2sql added a
LIMIT to it, and a line when the result was cut at the cap. It prints no rows.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner, Result

from nlp2sql.cli import cli
from nlp2sql.config.settings import Settings

SQL = "SELECT region, count(*) FROM users GROUP BY region"
EXECUTED = f"{SQL} LIMIT 1001"
EXECUTED_LINE = (
    "[INFO] Executed SQL (LIMIT 1001 added by nlp2sql to read at most 1,000 rows): "
    "SELECT region, count(*) FROM users GROUP BY region LIMIT 1001"
)
CUT_LINE = (
    "[INFO] Read 1,000 rows: the result was cut at --max-rows 1000 (the SQL has no LIMIT). "
    "Use --max-rows all for every row."
)


def _result(
    sql: str = SQL,
    *,
    success: bool | None = True,
    truncated: bool = True,
    executed_sql: str = EXECUTED,
    row_limit: int | None = 1000,
) -> dict[str, Any]:
    run = {"row_count": 1000, "execution_time_ms": 3.0, "truncated": truncated, "row_limit": row_limit}
    run["executed_sql"] = executed_sql
    execution: dict[str, Any] = {"enabled": success is not None, "success": success}
    if success:
        execution["result"] = run
    return {
        "sql": sql,
        "confidence": 0.9,
        "tokens_used": 42,
        "validation": {"is_valid": True, "errors": [], "warnings": []},
        "truncated": truncated if success else False,
        "row_limit": row_limit if success else None,
        "metadata": {"execution_validation": execution},
    }


def _query(*options: str, result: dict[str, Any] | None = None) -> tuple[Result, AsyncMock]:
    fake_service = MagicMock()
    fake_service.generate_sql = AsyncMock(return_value=result or _result())
    with patch("nlp2sql.cli.create_and_initialize_service", new_callable=AsyncMock, return_value=fake_service):
        outcome = CliRunner().invoke(
            cli,
            [
                "query",
                "--database-url",
                "postgresql://user:pass@localhost:5432/db",
                "--question",
                "How many users per region?",
                "--api-key",
                "test-key",
                *options,
            ],
        )
    return outcome, fake_service.generate_sql


@pytest.fixture(autouse=True)
def no_max_rows_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings as without NLP2SQL_MAX_ROWS, whatever the shell running the tests exports."""
    monkeypatch.delenv("NLP2SQL_MAX_ROWS", raising=False)
    monkeypatch.setattr("nlp2sql.cli.settings", Settings(_env_file=None))


@pytest.mark.parametrize(
    ("options", "sent"),
    [(("--max-rows", "5"), 5), (("--max-rows", "all"), None), (("--max-rows", "ALL"), None)],
    ids=["number", "all", "all-upper"],
)
def test_the_option_goes_to_the_question(options: tuple[str, ...], sent: int | None) -> None:
    outcome, generate_sql = _query(*options, "--validate")

    assert outcome.exit_code == 0, outcome.output
    assert generate_sql.await_args.kwargs["max_rows"] == sent


def test_without_the_option_the_service_decides() -> None:
    outcome, generate_sql = _query("--validate")
    capped, capped_sql = _query("--validate", "--max-rows", "20")

    assert (outcome.exit_code, capped.exit_code) == (0, 0), outcome.output + capped.output
    # NLP2SQL_MAX_ROWS, else 1000
    assert "max_rows" not in generate_sql.await_args.kwargs
    assert capped_sql.await_args.kwargs["max_rows"] == 20  # noqa: PLR2004


@pytest.mark.parametrize("value", ["0", "-1", "abc", "1.5", "1,000", ""])
def test_another_value_is_a_usage_error(value: str) -> None:
    outcome, generate_sql = _query("--validate", "--max-rows", value)

    assert outcome.exit_code == 2, outcome.output  # noqa: PLR2004
    assert "--max-rows must be a whole number of 1 or more, or all" in outcome.output
    generate_sql.assert_not_awaited()


def test_the_lines_follow_the_verdict_in_order() -> None:
    outcome, _ = _query("--validate", "--max-rows", "1000")

    assert outcome.exit_code == 0, outcome.output
    lines = outcome.stdout.splitlines()
    verdict = lines.index("[OK] SQL validation: Passed")
    assert lines[verdict + 1 : verdict + 3] == [EXECUTED_LINE, CUT_LINE]
    assert "[INFO] SQL not executed" not in outcome.stdout


@pytest.mark.parametrize(
    ("environment", "options", "source"),
    [
        (None, ("--max-rows", "1000"), "--max-rows 1000"),
        ("1000", (), "NLP2SQL_MAX_ROWS=1000"),
        (None, (), "--max-rows 1000, the default"),
    ],
    ids=["option", "environment", "default"],
)
def test_the_cut_line_names_where_the_cap_came_from(
    monkeypatch: pytest.MonkeyPatch, environment: str | None, options: tuple[str, ...], source: str
) -> None:
    if environment is not None:
        monkeypatch.setenv("NLP2SQL_MAX_ROWS", environment)
        monkeypatch.setattr("nlp2sql.cli.settings", Settings(_env_file=None))

    outcome, _ = _query("--validate", *options)

    assert outcome.exit_code == 0, outcome.output
    assert (
        f"[INFO] Read 1,000 rows: the result was cut at {source} (the SQL has no LIMIT). "
        "Use --max-rows all for every row."
    ) in outcome.stdout.splitlines()


@pytest.mark.parametrize(
    ("sql", "executed_sql", "why"),
    [
        (
            "WITH x AS (SELECT g FROM t LIMIT 5000) SELECT g FROM x",
            "WITH x AS (SELECT g FROM t LIMIT 5000) SELECT g FROM x LIMIT 1001",
            "the SQL has no outer LIMIT",
        ),
        ("SELECT g FROM t LIMIT 3000000", "SELECT g FROM t LIMIT 3000000", "the SQL returns more rows"),
        (
            "SELECT g FROM t ORDER BY g FETCH FIRST 5000 ROWS ONLY",
            "SELECT g FROM t ORDER BY g FETCH FIRST 5000 ROWS ONLY",
            "the SQL returns more rows",
        ),
    ],
    ids=["limit-in-a-cte", "larger-limit", "fetch-first"],
)
def test_the_cut_line_says_why_the_database_had_more_rows(sql: str, executed_sql: str, why: str) -> None:
    outcome, _ = _query("--validate", result=_result(sql, executed_sql=executed_sql))

    assert outcome.exit_code == 0, outcome.output
    assert (
        f"[INFO] Read 1,000 rows: the result was cut at --max-rows 1000, the default ({why}). "
        "Use --max-rows all for every row."
    ) in outcome.stdout.splitlines()
    # The executed SQL is printed only when nlp2sql changed it
    assert ("[INFO] Executed SQL" in outcome.stdout) is (executed_sql != sql)


def test_a_cap_of_one_row_is_one_row() -> None:
    result = _result(executed_sql=f"{SQL} LIMIT 2", row_limit=1)
    result["metadata"]["execution_validation"]["result"]["row_count"] = 1

    outcome, _ = _query("--validate", "--max-rows", "1", result=result)

    assert outcome.exit_code == 0, outcome.output
    lines = outcome.stdout.splitlines()
    assert f"[INFO] Executed SQL (LIMIT 2 added by nlp2sql to read at most 1 row): {SQL} LIMIT 2" in lines
    assert (
        "[INFO] Read 1 row: the result was cut at --max-rows 1 (the SQL has no LIMIT). "
        "Use --max-rows all for every row."
    ) in lines


def test_a_result_that_was_not_cut_has_only_the_executed_sql() -> None:
    outcome, _ = _query("--validate", result=_result(truncated=False))

    assert outcome.exit_code == 0, outcome.output
    assert EXECUTED_LINE in outcome.stdout.splitlines()
    assert "[INFO] Read " not in outcome.stdout


def test_no_lines_when_nothing_ran() -> None:
    # Without --validate the option is accepted, and changes nothing
    outcome, _ = _query("--max-rows", "5", result=_result(success=None))

    assert outcome.exit_code == 0, outcome.output
    assert "[INFO] SQL not executed (use --validate to run it)" in outcome.stdout
    assert "[INFO] Executed SQL" not in outcome.stdout
    assert "[INFO] Read " not in outcome.stdout


def test_a_failed_execution_shows_the_sql_with_the_limit_nlp2sql_added() -> None:
    # The database error can quote the LIMIT: the SQL it ran is printed with it
    result = _result(success=False)
    result["validation"] = {
        "is_valid": False,
        "errors": ['Execution failed: Query execution failed: syntax error at or near "LIMIT"'],
        "warnings": [],
        "executed_sql": EXECUTED,
    }
    result["metadata"]["execution_validation"]["executed_sql"] = EXECUTED

    outcome, _ = _query("--validate", result=result)

    assert outcome.exit_code == 0, outcome.output
    assert EXECUTED_LINE in outcome.stdout.splitlines()
    assert "[INFO] Read " not in outcome.stdout


def test_the_help_names_the_option() -> None:
    outcome = CliRunner().invoke(cli, ["query", "--help"])

    assert "--max-rows" in outcome.output
    assert "Default: NLP2SQL_MAX_ROWS, else 1000" in " ".join(outcome.output.split())
