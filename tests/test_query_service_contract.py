"""Contract of QueryGenerationService.generate_sql with fake collaborators (no DB, no LLM)."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from nlp2sql.adapters.default_error_classifier import DefaultErrorClassifier
from nlp2sql.adapters.default_repair_policy import DefaultRepairPolicy
from nlp2sql.config.settings import settings
from nlp2sql.core.entities import DatabaseType
from nlp2sql.core.sql_safety import is_safe_query
from nlp2sql.exceptions import SchemaException, SecurityException
from nlp2sql.ports.ai_provider import QueryResponse
from nlp2sql.services.query_service import QueryGenerationService

SCHEMA_CONTEXT = "Table: users\nColumns:\n  - id integer NOT NULL\n  - is_active boolean NULL"


def _service(sql: str = "SELECT COUNT(*) FROM users") -> QueryGenerationService:
    ai_provider = MagicMock()
    # A provider with no max_tokens or temperature of its own: Settings decide
    ai_provider.default_max_tokens = None
    ai_provider.default_temperature = None
    ai_provider.generate_query = AsyncMock(
        return_value=QueryResponse(sql=sql, explanation="", confidence=0.9, tokens_used=10, provider="fake")
    )
    ai_provider.validate_query = AsyncMock(return_value={"is_valid": True, "errors": [], "warnings": []})

    service = QueryGenerationService(ai_provider=ai_provider, schema_repository=MagicMock())
    service.schema_manager = MagicMock()
    service.schema_manager.find_relevant_tables = AsyncMock(return_value=[("users", 0.9)])
    service.schema_manager.get_optimal_schema_context = AsyncMock(return_value=SCHEMA_CONTEXT)
    service._validate_column_names = AsyncMock(return_value=[])
    return service


class TestSchemaBudget:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("max_tokens", [None, 300, 1000, 4000])
    async def test_schema_budget_ignores_response_max_tokens(self, max_tokens):
        service = _service()

        await service.generate_sql("How many users are there?", DatabaseType.POSTGRES, max_tokens=max_tokens)

        schema_budget = service.schema_manager.get_optimal_schema_context.await_args.args[2]
        assert schema_budget == settings.max_schema_tokens

    @pytest.mark.asyncio
    async def test_max_tokens_still_caps_the_response(self):
        service = _service()

        await service.generate_sql("How many users are there?", DatabaseType.POSTGRES, max_tokens=300)

        context = service.ai_provider.generate_query.await_args.args[0]
        assert context.max_tokens == 300


class TestValidity:
    """is_valid must reflect read-only safety and execution, not only the LLM judge."""

    @pytest.mark.asyncio
    async def test_write_query_is_invalid_in_generate_only(self):
        service = _service(sql="DELETE FROM users WHERE is_active = false")

        result = await service.generate_sql("Remove inactive users", DatabaseType.POSTGRES)

        assert result["validation"]["is_valid"] is False
        assert any("Not a read-only query" in error for error in result["validation"]["errors"])

    @pytest.mark.asyncio
    async def test_failed_execution_makes_the_result_invalid(self):
        service = _service()
        service.execution_port = MagicMock()
        service.execution_port.execute_readonly = AsyncMock(side_effect=RuntimeError('relation "users" does not exist'))

        result = await service.generate_sql(
            "How many users are there?", DatabaseType.POSTGRES, execution_mode="generate_and_validate"
        )

        assert result["metadata"]["execution_validation"]["success"] is False
        assert result["validation"]["is_valid"] is False
        assert any("Execution failed" in error for error in result["validation"]["errors"])

    @pytest.mark.asyncio
    async def test_successful_execution_keeps_the_result_valid(self):
        service = _service()
        service.execution_port = MagicMock()
        service.execution_port.execute_readonly = AsyncMock(return_value={"row_count": 1, "execution_time_ms": 2.0})

        result = await service.generate_sql(
            "How many users are there?", DatabaseType.POSTGRES, execution_mode="generate_and_validate"
        )

        assert result["validation"]["is_valid"] is True


# What the Anthropic and Gemini adapters answer when their validation call fails
SWALLOWED_FAILURE = {
    "is_valid": True,
    "issues": [],
    "suggestions": [],
    "complexity": "moderate",
    "error": "Validation error: Connection error.",
}


class TestLlmValidationFailsClosed:
    """A review the provider could not do is never an approval."""

    @staticmethod
    def _reviewing_service(
        answer: object = None, error: Exception | None = None, sql: str = "SELECT COUNT(*) FROM users"
    ) -> QueryGenerationService:
        service = _service(sql=sql)
        service.llm_validation = True
        service.ai_provider.validate_query = AsyncMock(return_value=answer, side_effect=error)
        return service

    @pytest.mark.asyncio
    async def test_a_provider_that_raises_does_not_approve_the_query(self) -> None:
        service = self._reviewing_service(error=RuntimeError("connection refused"))

        result = await service.generate_sql("How many users are there?", DatabaseType.POSTGRES)

        assert result["sql"] == "SELECT COUNT(*) FROM users"
        assert result["validation"]["is_valid"] is False
        assert result["validation"]["llm_validation_error"] == "connection refused"
        assert result["validation"]["errors"] == ["LLM validation unavailable: connection refused"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "answer",
        [None, "not json", {}, {"errors": []}, {"is_valid": "true"}],
        ids=["none", "text", "empty", "no-verdict", "string-verdict"],
    )
    async def test_an_answer_without_a_verdict_does_not_approve_the_query(self, answer: object) -> None:
        service = self._reviewing_service(answer=answer)

        result = await service.generate_sql("How many users are there?", DatabaseType.POSTGRES)

        assert result["sql"] == "SELECT COUNT(*) FROM users"
        assert result["validation"]["is_valid"] is False
        assert result["validation"]["llm_validation_error"]

    @pytest.mark.asyncio
    async def test_a_swallowed_failure_does_not_approve_the_query(self) -> None:
        service = self._reviewing_service(answer=dict(SWALLOWED_FAILURE))

        result = await service.generate_sql("How many users are there?", DatabaseType.POSTGRES)

        assert result["validation"]["is_valid"] is False
        assert result["validation"]["llm_validation_error"] == "Validation error: Connection error."

    @pytest.mark.asyncio
    async def test_an_unreviewed_query_is_not_cached(self) -> None:
        service = self._reviewing_service(answer=dict(SWALLOWED_FAILURE))
        service.cache = MagicMock()
        service.cache.get = AsyncMock(return_value=None)
        service.cache.set = AsyncMock()

        await service.generate_sql("How many users are there?", DatabaseType.POSTGRES)

        service.cache.set.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_errors_is_there_whatever_the_provider_calls_it(self) -> None:
        service = self._reviewing_service(answer={"is_valid": True, "issues": [], "suggestions": []})

        result = await service.generate_sql("How many users are there?", DatabaseType.POSTGRES)

        assert result["validation"]["is_valid"] is True
        assert result["validation"]["errors"] == []
        assert "llm_validation_error" not in result["validation"]

    @pytest.mark.asyncio
    async def test_the_providers_issues_and_the_service_checks_share_errors(self) -> None:
        service = self._reviewing_service(
            answer={"is_valid": False, "issues": ["users has no column deleted_at"]},
            sql="DELETE FROM users WHERE is_active = false",
        )

        result = await service.generate_sql("Remove inactive users", DatabaseType.POSTGRES)

        errors = result["validation"]["errors"]
        assert errors[0] == "users has no column deleted_at"
        assert any("Not a read-only query" in error for error in errors)
        assert "issues" not in result["validation"]

    @pytest.mark.asyncio
    async def test_validate_reports_a_failed_review_instead_of_raising(self) -> None:
        service = _service()
        service.ai_provider.validate_query = AsyncMock(side_effect=RuntimeError("connection refused"))

        result = await service.validate_sql("SELECT COUNT(*) FROM users", DatabaseType.POSTGRES)

        assert result["is_valid"] is False
        assert result["llm_validation_error"] == "connection refused"
        assert result["tokens_used"] == 0

    @pytest.mark.asyncio
    async def test_validate_does_not_trust_a_swallowed_failure(self) -> None:
        service = _service()
        service.ai_provider.validate_query = AsyncMock(return_value=dict(SWALLOWED_FAILURE))

        result = await service.validate_sql("SELECT COUNT(*) FROM users", DatabaseType.POSTGRES)

        assert result["is_valid"] is False
        assert result["errors"] == ["LLM validation unavailable: Validation error: Connection error."]


class TestLlmValidationAndTokenUsage:
    """LLM validation is opt-in, and tokens_used covers every LLM call of a question."""

    @pytest.mark.asyncio
    async def test_llm_validation_is_off_by_default(self):
        service = _service()

        result = await service.generate_sql("How many users are there?", DatabaseType.POSTGRES)

        service.ai_provider.validate_query.assert_not_awaited()
        assert result["validation"]["is_valid"] is True
        assert result["validation"]["llm_validation"] is False
        assert result["tokens_used"] == 10
        assert result["metadata"]["token_usage"] == {"total": 10, "generation": 10, "validation": 0, "llm_calls": 1}

    @pytest.mark.asyncio
    async def test_llm_validation_on_request_counts_its_tokens(self):
        service = _service()
        service.llm_validation = True
        service.ai_provider.validate_query = AsyncMock(
            return_value={"is_valid": True, "errors": [], "warnings": [], "_tokens_used": 7}
        )

        result = await service.generate_sql("How many users are there?", DatabaseType.POSTGRES)

        service.ai_provider.validate_query.assert_awaited_once()
        assert result["tokens_used"] == 17
        assert result["metadata"]["token_usage"] == {"total": 17, "generation": 10, "validation": 7, "llm_calls": 2}
        assert "_tokens_used" not in result["validation"]

    @pytest.mark.asyncio
    async def test_llm_validation_verdict_still_applies_when_enabled(self):
        service = _service()
        service.llm_validation = True
        service.ai_provider.validate_query = AsyncMock(
            return_value={"is_valid": False, "errors": ["wrong join"], "warnings": [], "_tokens_used": 7}
        )

        result = await service.generate_sql("How many users are there?", DatabaseType.POSTGRES)

        assert result["validation"]["is_valid"] is False

    @pytest.mark.asyncio
    async def test_repair_calls_are_counted(self):
        service = _service()
        service.error_classifier = DefaultErrorClassifier()
        service.repair_policy = DefaultRepairPolicy(max_attempts=2)
        service.execution_port = MagicMock()
        service.execution_port.execute_readonly = AsyncMock(
            side_effect=[RuntimeError('column "user_name" does not exist'), {"row_count": 1, "execution_time_ms": 1.0}]
        )

        result = await service.generate_sql(
            "How many users are there?", DatabaseType.POSTGRES, execution_mode="generate_validate_repair"
        )

        assert result["metadata"]["execution_validation"]["success"] is True
        assert result["tokens_used"] == 20
        assert result["metadata"]["token_usage"]["llm_calls"] == 2


MODES = ["generate_only", "generate_and_validate", "generate_validate_repair"]
REASON = "The schema has no weather data."
NO_QUERY = f"No query: the model did not write SQL for this question: {REASON}"


def _service_with_execution(*answers: str | None, explanation: str = REASON) -> QueryGenerationService:
    """A service that can execute, repair and review: the model gives ``answers`` in turn."""
    service = _service()
    service.ai_provider.generate_query = AsyncMock(
        side_effect=[
            QueryResponse(sql=sql, explanation=explanation, confidence=0.0, tokens_used=10, provider="fake")
            for sql in answers
        ]
    )
    service.llm_validation = True
    service.error_classifier = DefaultErrorClassifier()
    service.repair_policy = DefaultRepairPolicy(max_attempts=3)
    service.execution_port = MagicMock()
    service.execution_port.execute_readonly = AsyncMock(return_value={"row_count": 1, "execution_time_ms": 1.0})
    return service


class TestAnswerWithNoSql:
    """An answer with no SQL is not a query: not checked, reviewed, executed or repaired."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize(
        "sql",
        [
            "",
            "  \n\t ",
            "-- The schema has no weather data",
            "/* no weather data */",
            None,
            "\u00a0",
            "\ufeff-- The schema has no weather data",
        ],
        ids=[
            "empty",
            "blank",
            "dash-comment",
            "block-comment",
            "null",
            "no-break-space",
            "byte-order-mark-and-comment",
        ],
    )
    async def test_one_call_and_nothing_runs(self, sql: str | None, mode: str) -> None:
        service = _service_with_execution(sql)

        result = await service.generate_sql(
            "What was the weather in Madrid yesterday?", DatabaseType.POSTGRES, execution_mode=mode
        )

        service.ai_provider.generate_query.assert_awaited_once()
        service.ai_provider.validate_query.assert_not_awaited()
        service.execution_port.execute_readonly.assert_not_awaited()
        service._validate_column_names.assert_not_awaited()
        validation = result["validation"]
        assert validation["is_valid"] is False
        assert validation["errors"] == [NO_QUERY]
        assert validation["no_query_reason"] == REASON
        assert result["metadata"]["execution_validation"] == {"enabled": mode != "generate_only", "success": None}
        assert result["metadata"]["repair_attempts"] == []
        assert result["metadata"]["token_usage"]["llm_calls"] == 1

    @pytest.mark.asyncio
    async def test_a_hash_comment_is_no_sql_under_mysql_rules(self) -> None:
        service = _service_with_execution("# The schema has no weather data")

        result = await service.generate_sql(
            "What was the weather in Madrid yesterday?", DatabaseType.MYSQL, execution_mode="generate_validate_repair"
        )

        service.execution_port.execute_readonly.assert_not_awaited()
        assert result["validation"]["errors"] == [NO_QUERY]

    @pytest.mark.asyncio
    async def test_the_reason_is_in_the_errors_without_the_explanation(self) -> None:
        service = _service_with_execution("")

        result = await service.generate_sql(
            "What was the weather in Madrid yesterday?", DatabaseType.POSTGRES, include_explanation=False
        )

        assert result["explanation"] is None
        assert result["validation"]["errors"] == [NO_QUERY]

    @pytest.mark.asyncio
    async def test_an_answer_with_no_reason(self) -> None:
        service = _service_with_execution("", explanation="")

        result = await service.generate_sql("What was the weather in Madrid yesterday?", DatabaseType.POSTGRES)

        assert result["validation"]["errors"] == ["No query: the model did not write SQL for this question"]
        assert result["validation"]["no_query_reason"] == "The model gave no reason."

    @pytest.mark.asyncio
    async def test_a_repair_with_no_sql_stops_the_loop(self) -> None:
        answers = ["SELECT user_name FROM users", ""]
        service = _service_with_execution(*answers)
        service.execution_port.execute_readonly = AsyncMock(
            side_effect=RuntimeError('column "user_name" does not exist')
        )

        result = await service.generate_sql(
            "How many users are there?", DatabaseType.POSTGRES, execution_mode="generate_validate_repair"
        )

        assert service.ai_provider.generate_query.await_count == len(answers)
        service.execution_port.execute_readonly.assert_awaited_once()
        assert service.ai_provider.validate_query.await_count == 1
        assert result["validation"]["errors"] == [NO_QUERY]
        assert [attempt["type"] for attempt in result["metadata"]["repair_attempts"]] == ["execution_repair"]

    @pytest.mark.asyncio
    async def test_a_column_retry_with_no_sql_stops_the_loop(self) -> None:
        answers = ["SELECT user_name FROM users", ""]
        service = _service_with_execution(*answers)
        service._validate_column_names = AsyncMock(return_value=["Unknown column: users.user_name"])

        result = await service.generate_sql(
            "How many users are there?", DatabaseType.POSTGRES, execution_mode="generate_and_validate"
        )

        assert service.ai_provider.generate_query.await_count == len(answers)
        service.execution_port.execute_readonly.assert_not_awaited()
        assert result["validation"]["errors"] == [NO_QUERY]
        assert [attempt["type"] for attempt in result["metadata"]["repair_attempts"]] == ["column_retry"]

    @pytest.mark.asyncio
    async def test_a_no_query_answer_is_not_cached(self) -> None:
        service = _service_with_execution("")
        service.cache = MagicMock()
        service.cache.get = AsyncMock(return_value=None)
        service.cache.set = AsyncMock()

        await service.generate_sql("What was the weather in Madrid yesterday?", DatabaseType.POSTGRES)

        service.cache.set.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", MODES)
    async def test_a_delete_is_still_not_a_read_only_query(self, mode: str) -> None:
        service = _service_with_execution(*["DELETE FROM users WHERE is_active = false"] * 4)
        service.execution_port.execute_readonly = AsyncMock(
            side_effect=SecurityException("Query rejected: Query contains prohibited operation")
        )

        result = await service.generate_sql("Remove inactive users", DatabaseType.POSTGRES, execution_mode=mode)

        validation = result["validation"]
        assert validation["is_valid"] is False
        assert any("Not a read-only query" in error for error in validation["errors"])
        assert "no_query_reason" not in validation


CHANGE_QUESTION = "Delete all the cancelled orders."
CHANGE_WARNING = (
    'The question asks to change data ("delete"). nlp2sql only runs read-only queries, so nothing was changed.'
)


async def _execute_like_the_repository(
    sql: str, timeout_seconds: int = 30, limit: int | None = None
) -> dict[str, object]:
    """The read-only check of execute_query, then a result for any query that passes it."""
    del timeout_seconds, limit
    is_safe, reason = is_safe_query(sql)
    if not is_safe:
        raise SecurityException(f"Query rejected: {reason}")
    return {"row_count": 1, "execution_time_ms": 1.0}


class TestQuestionsThatAskToChangeData:
    """nlp2sql only reads: a question that asks for a change gets a warning, whatever the SQL."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", MODES)
    async def test_a_select_in_place_of_the_change_passes_with_a_warning(self, mode: str) -> None:
        service = _service_with_execution("SELECT * FROM orders WHERE status = 'cancelled'")

        result = await service.generate_sql(CHANGE_QUESTION, DatabaseType.POSTGRES, execution_mode=mode)

        validation = result["validation"]
        assert validation["is_valid"] is True
        # Once, after the warnings of the checks
        assert validation["warnings"][-1] == CHANGE_WARNING
        assert validation["warnings"].count(CHANGE_WARNING) == 1
        assert validation["change_request_warning"] == CHANGE_WARNING

    @pytest.mark.asyncio
    async def test_a_question_that_reads_has_no_warning(self) -> None:
        service = _service()

        result = await service.generate_sql("How many users are there?", DatabaseType.POSTGRES)

        assert result["validation"]["warnings"] == []
        assert "change_request_warning" not in result["validation"]

    @pytest.mark.asyncio
    async def test_the_warning_comes_with_a_rejected_write(self) -> None:
        service = _service(sql="DELETE FROM orders WHERE status = 'cancelled'")

        result = await service.generate_sql(CHANGE_QUESTION, DatabaseType.POSTGRES)

        validation = result["validation"]
        assert validation["is_valid"] is False
        assert any("Not a read-only query" in error for error in validation["errors"])
        assert validation["change_request_warning"] == CHANGE_WARNING

    @pytest.mark.asyncio
    async def test_the_warning_comes_with_an_answer_with_no_sql(self) -> None:
        service = _service_with_execution("", explanation="nlp2sql cannot delete rows.")

        result = await service.generate_sql(CHANGE_QUESTION, DatabaseType.POSTGRES)

        validation = result["validation"]
        assert validation["no_query_reason"] == "nlp2sql cannot delete rows."
        # Once, after the warnings of the checks
        assert validation["warnings"][-1] == CHANGE_WARNING
        assert validation["warnings"].count(CHANGE_WARNING) == 1

    @pytest.mark.asyncio
    async def test_the_warning_survives_the_column_retry(self) -> None:
        service = _service_with_execution("SELECT reason FROM orders", "SELECT id FROM orders")
        service._validate_column_names = AsyncMock(side_effect=[["Unknown column: orders.reason"], []])

        result = await service.generate_sql(CHANGE_QUESTION, DatabaseType.POSTGRES)

        assert [attempt["type"] for attempt in result["metadata"]["repair_attempts"]] == ["column_retry"]
        assert result["validation"]["warnings"].count(CHANGE_WARNING) == 1

    @pytest.mark.asyncio
    async def test_the_warning_survives_a_repair(self) -> None:
        service = _service_with_execution("SELECT reason FROM orders", "SELECT id FROM orders")
        service.execution_port.execute_readonly = AsyncMock(
            side_effect=[RuntimeError('column "reason" does not exist'), {"row_count": 1, "execution_time_ms": 1.0}]
        )

        result = await service.generate_sql(
            CHANGE_QUESTION, DatabaseType.POSTGRES, execution_mode="generate_validate_repair"
        )

        assert [attempt["type"] for attempt in result["metadata"]["repair_attempts"]] == ["execution_repair"]
        assert result["validation"]["is_valid"] is True
        assert result["validation"]["warnings"].count(CHANGE_WARNING) == 1


class TestRefusedWritesAreNotRepaired:
    """A write refused by nlp2sql's own check is not sent back to the model."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("database_type", [DatabaseType.POSTGRES, DatabaseType.MYSQL])
    async def test_a_refused_delete_is_not_repaired_into_a_select(self, database_type: DatabaseType) -> None:
        # Before, the repair asked for read-only SQL, got this SELECT, and the result was valid
        service = _service_with_execution(
            "DELETE FROM orders WHERE status = 'cancelled'", "SELECT * FROM orders WHERE status = 'cancelled'"
        )
        service.execution_port.execute_readonly = AsyncMock(side_effect=_execute_like_the_repository)

        result = await service.generate_sql(CHANGE_QUESTION, database_type, execution_mode="generate_validate_repair")

        service.ai_provider.generate_query.assert_awaited_once()
        service.execution_port.execute_readonly.assert_awaited_once()
        execution = result["metadata"]["execution_validation"]
        assert execution["error_category"] == "read_only"
        assert execution["decision"] == "non_retryable:read_only"
        assert result["metadata"]["repair_attempts"] == []
        assert result["sql"] == "DELETE FROM orders WHERE status = 'cancelled'"
        assert result["validation"]["is_valid"] is False
        assert (
            "Execution failed: Query rejected: Only SELECT, WITH, or EXPLAIN queries are allowed"
            in result["validation"]["errors"]
        )

    @pytest.mark.asyncio
    async def test_a_prohibited_function_in_a_select_is_still_repaired(self) -> None:
        service = _service_with_execution("SELECT pg_sleep(1), COUNT(*) FROM users", "SELECT COUNT(*) FROM users")
        service.execution_port.execute_readonly = AsyncMock(side_effect=_execute_like_the_repository)

        result = await service.generate_sql(
            "How many users are there?", DatabaseType.POSTGRES, execution_mode="generate_validate_repair"
        )

        assert service.ai_provider.generate_query.await_count == service.execution_port.execute_readonly.await_count
        assert [attempt["error_category"] for attempt in result["metadata"]["repair_attempts"]] == [
            "function_not_supported"
        ]
        assert result["sql"] == "SELECT COUNT(*) FROM users"
        assert result["validation"]["is_valid"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("database_type", "sql"),
        [
            (DatabaseType.POSTGRES, "SELECT id FROM orders FOR UPDATE"),
            (DatabaseType.MYSQL, "SELECT id, INSERT(status, 1, 0, 'x') FROM orders"),
        ],
        ids=["for-update", "insert-function-mysql"],
    )
    async def test_a_read_with_update_or_insert_in_it_is_still_repaired(
        self, database_type: DatabaseType, sql: str
    ) -> None:
        # A row lock and MySQL's INSERT() string function read: a new query can do without them
        service = _service_with_execution(sql, "SELECT id FROM orders")
        service.execution_port.execute_readonly = AsyncMock(side_effect=_execute_like_the_repository)

        result = await service.generate_sql(
            "Which orders are there?", database_type, execution_mode="generate_validate_repair"
        )

        assert service.ai_provider.generate_query.await_count == service.execution_port.execute_readonly.await_count
        assert [attempt["error_category"] for attempt in result["metadata"]["repair_attempts"]] == ["execution_error"]
        assert result["sql"] == "SELECT id FROM orders"
        assert result["validation"]["is_valid"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("database_type", [DatabaseType.POSTGRES, DatabaseType.MYSQL])
    async def test_a_read_with_a_write_keyword_as_a_name_is_still_repaired(self, database_type: DatabaseType) -> None:
        # The check refuses the alias drop like a DROP, and the repair can rename it
        answers = (
            "SELECT name, last_month - this_month AS drop FROM stores ORDER BY drop DESC",
            "SELECT name, last_month - this_month AS decline FROM stores ORDER BY decline DESC",
        )
        service = _service_with_execution(*answers)
        service.execution_port.execute_readonly = AsyncMock(side_effect=_execute_like_the_repository)

        result = await service.generate_sql(
            "Which store had the biggest drop in sales?", database_type, execution_mode="generate_validate_repair"
        )

        assert service.ai_provider.generate_query.await_count == len(answers)
        assert service.execution_port.execute_readonly.await_count == len(answers)
        assert [attempt["error_category"] for attempt in result["metadata"]["repair_attempts"]] == ["execution_error"]
        assert result["sql"] == answers[1]
        assert result["validation"]["is_valid"] is True


ROWS = [{"id": number} for number in range(1, 6)]


class _PortWithoutLimit:
    """A custom execution port written before #160: it takes no limit and returns every row."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def execute_readonly(self, sql: str, timeout_seconds: int = 30) -> dict[str, object]:
        self.calls.append({"sql": sql, "timeout_seconds": timeout_seconds})
        return {"results": list(ROWS), "columns": ["id"], "row_count": len(ROWS), "execution_time_ms": 1.0}


class _PortInFrontOfARepository:
    """A port written before #160 that hands the SQL to a built-in repository without a limit.

    It gets the repository's answer at its default cap of 1000, for a query with more rows.
    """

    async def execute_readonly(self, sql: str, timeout_seconds: int = 30) -> dict[str, object]:
        rows = [{"id": number} for number in range(1, 1001)]
        return {
            "results": rows,
            "columns": ["id"],
            "row_count": len(rows),
            "execution_time_ms": 1.0,
            "truncated": True,
            "row_limit": 1000,
            "executed_sql": f"{sql} LIMIT 1001",
        }


class TestRowCap:
    """The row cap of a question that runs its SQL (#160): max_rows, else NLP2SQL_MAX_ROWS."""

    @staticmethod
    def _executing(port_result: dict[str, object] | None = None) -> QueryGenerationService:
        service = _service("SELECT id FROM users")
        service.execution_port = MagicMock()
        service.execution_port.execute_readonly = AsyncMock(
            return_value=port_result
            or {"results": [{"id": 1}], "columns": ["id"], "row_count": 1, "execution_time_ms": 1.0}
        )
        return service

    @pytest.mark.asyncio
    async def test_max_rows_goes_to_the_port_as_its_limit(self) -> None:
        service = self._executing()

        result = await service.generate_sql(
            "Which users are there?", DatabaseType.POSTGRES, execution_mode="generate_and_validate", max_rows=3
        )

        assert service.execution_port.execute_readonly.await_args.kwargs["limit"] == 3  # noqa: PLR2004
        assert (result["row_limit"], result["truncated"]) == (3, False)
        assert result["metadata"]["execution_validation"]["result"]["row_limit"] == 3  # noqa: PLR2004

    @pytest.mark.asyncio
    async def test_without_max_rows_the_setting_decides(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "max_rows", 7)
        service = self._executing()

        result = await service.generate_sql(
            "Which users are there?", DatabaseType.POSTGRES, execution_mode="generate_and_validate"
        )

        assert service.execution_port.execute_readonly.await_args.kwargs["limit"] == 7  # noqa: PLR2004
        assert result["row_limit"] == 7  # noqa: PLR2004

    @pytest.mark.asyncio
    async def test_none_keeps_every_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "max_rows", 2)
        service = self._executing(
            {"results": list(ROWS), "columns": ["id"], "row_count": len(ROWS), "execution_time_ms": 1.0}
        )

        result = await service.generate_sql(
            "Which users are there?", DatabaseType.POSTGRES, execution_mode="generate_and_validate", max_rows=None
        )

        assert service.execution_port.execute_readonly.await_args.kwargs["limit"] is None
        assert (len(result["rows"]), result["truncated"], result["row_limit"]) == (len(ROWS), False, None)

    @pytest.mark.asyncio
    async def test_a_port_without_a_limit_is_cut_in_memory(self) -> None:
        service = _service("SELECT id FROM users")
        port = _PortWithoutLimit()
        service.execution_port = port

        result = await service.generate_sql(
            "Which users are there?", DatabaseType.POSTGRES, execution_mode="generate_and_validate", max_rows=3
        )

        assert port.calls == [{"sql": "SELECT id FROM users", "timeout_seconds": 30}]
        assert result["rows"] == ROWS[:3]
        assert (result["truncated"], result["row_limit"]) == (True, 3)
        run = result["metadata"]["execution_validation"]["result"]
        assert (run["row_count"], run["truncated"], run["executed_sql"]) == (3, True, "SELECT id FROM users")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("max_rows", [5000, None], ids=["above-the-repository-default", "no-cap"])
    async def test_a_port_without_a_limit_reports_the_cap_its_repository_cut_at(self, max_rows: int | None) -> None:
        # A port written before #160 calls execute_query() without limit: the repository cuts at
        # its default of 1000, whatever max_rows says, and says so. The result was cut at 1000.
        service = _service("SELECT id FROM users")
        service.execution_port = _PortInFrontOfARepository()

        result = await service.generate_sql(
            "Which users are there?",
            DatabaseType.POSTGRES,
            execution_mode="generate_and_validate",
            max_rows=max_rows,
        )

        assert (len(result["rows"]), result["truncated"], result["row_limit"]) == (1000, True, 1000)
        run = result["metadata"]["execution_validation"]["result"]
        assert (run["row_count"], run["truncated"], run["row_limit"]) == (1000, True, 1000)

    @pytest.mark.asyncio
    async def test_a_port_that_cut_at_more_than_max_rows_reports_max_rows(self) -> None:
        service = _service("SELECT id FROM users")
        service.execution_port = _PortInFrontOfARepository()

        result = await service.generate_sql(
            "Which users are there?", DatabaseType.POSTGRES, execution_mode="generate_and_validate", max_rows=10
        )

        assert (len(result["rows"]), result["truncated"], result["row_limit"]) == (10, True, 10)

    @pytest.mark.asyncio
    async def test_the_port_s_cut_and_executed_sql_reach_the_result(self) -> None:
        service = self._executing(
            {
                "results": [{"id": 1}, {"id": 2}],
                "columns": ["id"],
                "row_count": 2,
                "execution_time_ms": 1.0,
                "truncated": True,
                "row_limit": 2,
                "executed_sql": "SELECT id FROM users LIMIT 3",
            }
        )

        result = await service.generate_sql(
            "Which users are there?", DatabaseType.POSTGRES, execution_mode="generate_and_validate", max_rows=2
        )

        assert result["sql"] == "SELECT id FROM users"
        assert (result["truncated"], result["row_limit"]) == (True, 2)
        run = result["metadata"]["execution_validation"]["result"]
        assert (run["truncated"], run["row_limit"]) == (True, 2)
        assert run["executed_sql"] == "SELECT id FROM users LIMIT 3"

    @pytest.mark.asyncio
    async def test_nothing_is_capped_when_nothing_runs(self) -> None:
        service = self._executing()

        result = await service.generate_sql("Which users are there?", DatabaseType.POSTGRES, max_rows=3)

        service.execution_port.execute_readonly.assert_not_awaited()
        assert (result["rows"], result["truncated"], result["row_limit"]) == (None, False, None)

    @pytest.mark.asyncio
    async def test_a_failed_execution_has_no_cap(self) -> None:
        service = self._executing()
        service.execution_port.execute_readonly = AsyncMock(side_effect=RuntimeError('relation "users" does not exist'))

        result = await service.generate_sql(
            "Which users are there?", DatabaseType.POSTGRES, execution_mode="generate_and_validate", max_rows=3
        )

        assert (result["rows"], result["truncated"], result["row_limit"]) == (None, False, None)
        assert "executed_sql" not in result["metadata"]["execution_validation"]
        assert "executed_sql" not in result["validation"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("value", "error"), [(0, ValueError), (-3, ValueError), (True, TypeError), ("all", TypeError)]
    )
    async def test_a_bad_max_rows_raises_before_the_model_is_called(
        self, value: object, error: type[Exception]
    ) -> None:
        service = self._executing()

        with pytest.raises(error, match="max_rows must be"):
            await service.generate_sql(
                "Which users are there?", DatabaseType.POSTGRES, execution_mode="generate_and_validate", max_rows=value
            )

        service.ai_provider.generate_query.assert_not_awaited()


class TestExecutedSqlOfAFailure:
    """A database error can quote the LIMIT a repository added: the SQL that ran goes with it (#160)."""

    ERROR = SchemaException(
        'Query execution failed: syntax error at or near "LIMIT"',
        {"executed_sql": "SELECT id FROM users LIMIT 1001"},
    )

    @staticmethod
    async def _failing(sql: str, error: Exception) -> dict[str, Any]:
        service = _service(sql)
        service.execution_port = MagicMock()
        service.execution_port.execute_readonly = AsyncMock(side_effect=error)
        return await service.generate_sql(
            "Which users are there?", DatabaseType.POSTGRES, execution_mode="generate_and_validate"
        )

    @pytest.mark.asyncio
    async def test_it_is_in_the_execution_metadata_and_the_validation(self) -> None:
        changed = await self._failing("SELECT id FROM users", self.ERROR)
        # Left out when the SQL ran as written: it is the SQL of the result
        as_written = await self._failing(
            "SELECT id FROM users LIMIT 5",
            SchemaException("Query execution failed: boom", {"executed_sql": "SELECT id FROM users LIMIT 5"}),
        )

        assert changed["validation"]["is_valid"] is False
        assert changed["metadata"]["execution_validation"]["executed_sql"] == "SELECT id FROM users LIMIT 1001"
        assert changed["validation"]["executed_sql"] == "SELECT id FROM users LIMIT 1001"
        assert "executed_sql" not in as_written["metadata"]["execution_validation"]
        assert "executed_sql" not in as_written["validation"]

    @pytest.mark.asyncio
    async def test_it_comes_with_a_failure_that_is_not_repaired(self) -> None:
        service = _service_with_execution("SELECT id FROM users")
        service.execution_port.execute_readonly = AsyncMock(
            side_effect=SchemaException(
                "Query execution failed: permission denied for schema private",
                {"executed_sql": "SELECT id FROM users LIMIT 1001"},
            )
        )

        result = await service.generate_sql(
            "Which users are there?", DatabaseType.POSTGRES, execution_mode="generate_validate_repair"
        )

        execution = result["metadata"]["execution_validation"]
        assert execution["decision"] == "non_retryable:permission"
        assert execution["executed_sql"] == "SELECT id FROM users LIMIT 1001"
        assert result["validation"]["executed_sql"] == "SELECT id FROM users LIMIT 1001"
