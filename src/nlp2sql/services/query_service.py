"""Main service for natural language to SQL conversion."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
import hashlib
import inspect
import json
import re
from datetime import datetime
from typing import Any


from ..config.settings import settings
from ..core.database_prompts import EXPLAIN_SQL
from ..core.entities import (
    DatabaseType,
    RepairContext,
    SemanticContext,
    SemanticValidationResult,
    SqlIntentPlan,
)
from ..core.row_limit import DEFAULT_MAX_ROWS, NOT_GIVEN, _NotGiven, check_max_rows, cut_rows
from ..core.sql_safety import has_statement, is_safe_query, statement_key
from ..core.statement_timeout import TIMEOUTS_REPAIRED
from ..exceptions import QueryGenerationException, SchemaNotFoundException, ValidationException
from ..ports.ai_provider import (
    AIProviderPort,
    QueryContext,
    QueryResponse,
    checked_validation,
    validation_unavailable,
)
from ..ports.cache import CachePort
from ..ports.embedding_provider import EmbeddingProviderPort
from ..ports.error_classifier import ErrorClassifierPort
from ..ports.example_repository import ExampleRepositoryPort
from ..ports.query_execution import QueryExecutionPort
from ..ports.query_optimizer import QueryOptimizerPort
from ..ports.query_validator import QueryValidatorPort
from ..ports.repair_policy import RepairPolicyPort
from ..ports.schema_repository import SchemaRepositoryPort
from ..ports.semantic_resolver import SemanticResolverPort
from ..ports.semantic_validator import SemanticValidatorPort
from ..schema.manager import SchemaManager
from ..utils.helpers import resolve_max_tokens
from ..utils.logger import get_logger
from .example_selection_service import ExampleSelectionService
from .prompt_assembly_service import PromptAssemblyService
from .query_analysis_service import QueryAnalysisService
from .query_repair_service import QueryRepairService
from .semantic_resolution_service import SemanticResolutionService
from .semantic_validation_service import SemanticValidationService
from .sql_intent_planning_service import SqlIntentPlanningService

logger = get_logger(__name__)

_NO_QUERY = "No query: the model did not write SQL for this question"
_NO_REASON = "The model gave no reason."
# Added to the error of a timeout when the repaired SQL is the SQL that timed out
_SAME_SQL_AFTER_TIMEOUT = "The repaired SQL is the same, so it was not run again."


def _timeouts_repaired(repair_attempts: list[dict[str, Any]]) -> int:
    """How many of the question's execution repairs were for a timeout."""
    return sum(
        1
        for attempt in repair_attempts
        if attempt.get("type") == "execution_repair" and attempt.get("error_category") == "timeout"
    )


def _takes_limit(method: Callable[..., Any]) -> bool:
    """Whether an ``execute_readonly`` takes ``limit``: a parameter of that name, or ``**kwargs``.

    Read at each call: tests and users replace ``service.execution_port`` after construction.
    """
    try:
        parameters = inspect.signature(method).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(parameter.name == "limit" or parameter.kind is parameter.VAR_KEYWORD for parameter in parameters)


def _row_limit_applied(max_rows: int | None, reported: object) -> int | None:
    """The cap the rows of a port were cut at: ``max_rows``, or a smaller one the port reports.

    A port that does not take ``limit`` and calls a repository's execute_query() without it
    gets the repository's default cap of 1000 rows, whatever ``max_rows`` says, and the
    repository's ``row_limit`` says so.
    """
    if isinstance(reported, bool) or not isinstance(reported, int):
        return max_rows
    return reported if max_rows is None or reported < max_rows else max_rows


def _executed_sql_of(error: BaseException, sql: str) -> str | None:
    """The SQL a repository ran when ``error`` happened, if it is not ``sql``.

    The built-in repositories put it in ``details["executed_sql"]`` of their SchemaException:
    with the LIMIT they added, a database error can quote SQL the model did not write.
    """
    details = getattr(error, "details", None)
    executed_sql = details.get("executed_sql") if isinstance(details, dict) else None
    return executed_sql if isinstance(executed_sql, str) and executed_sql != sql else None


def _no_query_validation(response: QueryResponse, llm_validation: bool) -> dict[str, Any]:
    """The verdict on an answer with no SQL (empty, blank, comments only or null).

    It is not valid, and its one error carries the model's reason. ``no_query_reason``
    marks the result, so a caller such as the MCP tool ``ask_database`` can tell it from
    a query that failed without reading the error text. No check ran on it.
    """
    reason = str(response.explanation or "").strip()
    return {
        "is_valid": False,
        "errors": [f"{_NO_QUERY}: {reason}" if reason else _NO_QUERY],
        "warnings": [],
        "llm_validation": llm_validation,
        "column_errors": [],
        "dialect_issues": [],
        "semantic_validation": SemanticValidationResult().to_metadata(),
        "no_query_reason": reason or _NO_REASON,
    }


@dataclass
class _TokenUsage:
    """Tokens spent by every LLM call made while answering one question."""

    generation: int = 0
    validation: int = 0
    llm_calls: int = 0

    def add_generation(self, response: QueryResponse) -> None:
        self.generation += response.tokens_used or 0
        # An adapter asks again once when the model's output is malformed.
        self.llm_calls += 1 + ((response.metadata or {}).get("format_retries") or 0)

    def add_validation(self, tokens: int) -> None:
        self.validation += tokens or 0
        self.llm_calls += 1

    @property
    def total(self) -> int:
        return self.generation + self.validation

    def to_metadata(self) -> dict[str, int]:
        return {
            "total": self.total,
            "generation": self.generation,
            "validation": self.validation,
            "llm_calls": self.llm_calls,
        }


@dataclass(frozen=True)
class GenerationParameters:
    """The ``max_tokens`` and ``temperature`` a question is asked with, and where each came from.

    A source is "question" (given to ``generate_sql``), "provider" (``ProviderConfig``, or
    the adapter's constructor) or "settings" (``NLP2SQL_MAX_TOKENS``, ``NLP2SQL_TEMPERATURE``,
    or their defaults).
    """

    max_tokens: int
    temperature: float
    max_tokens_source: str
    temperature_source: str


def _first_given(candidates: list[tuple[str, Any]], given: Callable[[Any], bool]) -> tuple[str, Any]:
    """The first ``(source, value)`` whose value counts as given; the last one when none does."""
    return next((candidate for candidate in candidates if given(candidate[1])), candidates[-1])


class QueryGenerationService:
    """Service for converting natural language to SQL."""

    def __init__(
        self,
        ai_provider: AIProviderPort,
        schema_repository: SchemaRepositoryPort,
        cache: CachePort | None = None,
        query_optimizer: QueryOptimizerPort | None = None,
        schema_filters: dict[str, Any] | None = None,
        embedding_provider: EmbeddingProviderPort | None = None,
        example_store: ExampleRepositoryPort | None = None,
        query_validator: QueryValidatorPort | None = None,
        schema_name: str = "public",
        execution_port: QueryExecutionPort | None = None,
        error_classifier: ErrorClassifierPort | None = None,
        repair_policy: RepairPolicyPort | None = None,
        semantic_resolver: SemanticResolverPort | None = None,
        semantic_validator: SemanticValidatorPort | None = None,
        llm_validation: bool | None = None,
    ):
        self.ai_provider = ai_provider
        self.schema_repository = schema_repository
        # Set by create_and_initialize_service(), which initializes the repository and
        # reads its tables before it builds the service: initialize() skips the repository's
        self._repository_initialized = False
        # Off by default: execution and the deterministic checks give a stronger signal
        # than asking the same model to review its own SQL, at no extra latency or cost.
        self.llm_validation = settings.llm_validation if llm_validation is None else llm_validation
        self.cache = cache
        self.query_optimizer = query_optimizer
        self.query_validator = query_validator
        self.schema_name = schema_name
        self.execution_port = execution_port
        self.error_classifier = error_classifier
        self.repair_policy = repair_policy

        self.schema_manager = SchemaManager(
            repository=schema_repository,
            cache=cache,
            embedding_provider=embedding_provider,
            schema_filters=schema_filters,
            schema_name=schema_name,
        )
        self.example_store = example_store
        self.max_examples = settings.max_examples
        self.cache_ttl_hours = settings.schema_refresh_interval_hours
        self.enable_query_optimization = True

        self.query_analysis_service = QueryAnalysisService()
        self.example_selection_service = ExampleSelectionService(
            example_store=example_store,
            max_examples=settings.max_examples,
            max_prompt_examples=settings.max_prompt_examples,
        )
        self.prompt_assembly_service = PromptAssemblyService()
        self.query_repair_service = QueryRepairService(ai_provider=ai_provider)
        self.semantic_resolution_service = SemanticResolutionService(semantic_resolver=semantic_resolver)
        self.sql_intent_planning_service = SqlIntentPlanningService()
        self.semantic_validation_service = SemanticValidationService(semantic_validator=semantic_validator)

    async def initialize(self, database_type: DatabaseType) -> None:
        """Initialize the service."""
        try:
            if not self._repository_initialized and hasattr(self.schema_repository, "initialize"):
                await self.schema_repository.initialize()

            await self.schema_manager.initialize(database_type)

            logger.info(
                "Query generation service initialized",
                provider=self.ai_provider.provider_type.value,
                database_type=database_type.value,
            )

        except SchemaNotFoundException:
            # Already a QueryGenerationException, with a message of its own
            raise
        except Exception as e:
            logger.error("Failed to initialize query service", error=str(e))
            raise QueryGenerationException(f"Service initialization failed: {e!s}") from e

    def _generation_parameters(
        self, max_tokens: int | None = None, temperature: float | None = None
    ) -> GenerationParameters:
        """``max_tokens`` and ``temperature`` of one question, and where each came from.

        The value given for the question, then the one the provider was configured with
        (``ProviderConfig``, or the adapter's constructor), then Settings
        (``NLP2SQL_MAX_TOKENS``, ``NLP2SQL_TEMPERATURE``). A ``max_tokens`` of 0 counts as
        not given. ``nlp2sql --verbose query`` prints what this returns. ``explain_query``
        asks with it too, and the built-in adapters give their LLM review the ``max_tokens``
        of a question asked without one, by the same rule (``resolve_max_tokens``).
        """
        max_tokens_source, resolved_max_tokens = resolve_max_tokens(
            question=max_tokens, provider=self.ai_provider.default_max_tokens
        )
        temperature_source, resolved_temperature = _first_given(
            [
                ("question", temperature),
                ("provider", self.ai_provider.default_temperature),
                ("settings", settings.default_temperature),
            ],
            given=lambda value: value is not None,
        )
        return GenerationParameters(
            max_tokens=resolved_max_tokens,
            temperature=resolved_temperature,
            max_tokens_source=max_tokens_source,
            temperature_source=temperature_source,
        )

    async def generate_sql(
        self,
        question: str,
        database_type: DatabaseType,
        max_tokens: int | None = None,
        temperature: float | None = None,
        include_explanation: bool = True,
        execution_mode: str = "generate_only",
        timeout_seconds: int = 30,
        semantic_context: SemanticContext | None = None,
        max_rows: int | _NotGiven | None = NOT_GIVEN,
    ) -> dict[str, Any]:
        """Generate SQL query from natural language question.

        Args:
            max_rows: Most rows to keep when the SQL is executed (an execution mode other than
                ``generate_only``). Not given: ``NLP2SQL_MAX_ROWS``, else 1000. None keeps every
                row and runs the SQL as written. At most ``max_rows + 1`` rows are read; the
                result's ``truncated`` is True when there were more. With the built-in
                repositories, ``LIMIT max_rows + 1`` is added to SQL whose outer query has no
                LIMIT, FETCH or OFFSET, and the SQL that ran is
                ``metadata["execution_validation"]["result"]["executed_sql"]``.

        Raises:
            TypeError: If ``max_rows`` is not a whole number or None. Raised before the model
                is called, and not wrapped in QueryGenerationException.
            ValueError: If ``max_rows`` is below 1, likewise.
        """
        cap = check_max_rows(settings.max_rows if max_rows is NOT_GIVEN else max_rows)
        try:
            start_time = datetime.now()
            parameters = self._generation_parameters(max_tokens, temperature)
            resolved_max_tokens, resolved_temperature = parameters.max_tokens, parameters.temperature

            retrieval_plan = self.query_analysis_service.analyze(question)
            semantic_context, retrieval_plan = await self.semantic_resolution_service.resolve(
                question=question,
                retrieval_plan=retrieval_plan,
                database_type=database_type,
                semantic_context=semantic_context,
            )

            semantic_signature = self._semantic_signature(semantic_context)
            # With schema filters, the key ends with their digest, as the SchemaManager's keys
            # do: a service with other filters that shares the cache must not get this answer
            cache_key = (
                f"query:{question}:{database_type.value}:{self.ai_provider.provider_type.value}:"
                f"{execution_mode}:{resolved_max_tokens}:{resolved_temperature}:{semantic_signature}"
                f"{self.schema_manager._cache_suffix}"
            )
            if self.cache and execution_mode == "generate_only" and not self.semantic_resolution_service.is_configured:
                cached_result = await self.cache.get(cache_key)
                if cached_result:
                    logger.debug("Query served from cache", question=question[:50])
                    return cached_result

            relevant_tables = await self.schema_manager.find_relevant_tables(
                retrieval_plan.retrieval_query,
                database_type,
                self.max_examples * 2,
            )
            # The schema budget is its own setting; max_tokens only caps the response.
            schema_context = await self.schema_manager.get_optimal_schema_context(
                retrieval_plan.retrieval_query,
                database_type,
                settings.max_schema_tokens,
            )
            examples = await self._find_relevant_examples(
                question,
                database_type,
                retrieval_plan,
                relevant_tables,
                semantic_context,
            )
            sql_intent_plan = self.sql_intent_planning_service.build(
                retrieval_plan=retrieval_plan,
                semantic_context=semantic_context,
                relevant_tables=list(relevant_tables),
                examples=examples,
            )

            query_context = self.prompt_assembly_service.build_query_context(
                question=question,
                database_type=database_type.value,
                schema_context=schema_context,
                retrieval_plan=retrieval_plan,
                examples=examples,
                semantic_context=semantic_context,
                sql_intent_plan=sql_intent_plan,
                max_tokens=resolved_max_tokens,
                temperature=resolved_temperature,
                metadata={
                    "service_version": "1.1",
                    "timestamp": start_time.isoformat(),
                    "relevant_tables": [table_name for table_name, _ in relevant_tables],
                },
            )

            token_usage = _TokenUsage()
            response, validation_result, execution_validation, repair_attempts = await self._generate_response_pipeline(
                query_context=query_context,
                database_type=database_type,
                execution_mode=execution_mode,
                timeout_seconds=timeout_seconds,
                semantic_context=semantic_context,
                sql_intent_plan=sql_intent_plan,
                token_usage=token_usage,
                max_rows=cap,
            )

            rows = execution_validation.pop("_rows", None)
            columns = execution_validation.pop("_columns", None)
            executed = execution_validation.get("success") is True

            if execution_validation.get("enabled") and execution_validation.get("success") is False:
                validation_result["errors"].append(
                    f"Execution failed: {execution_validation.get('error') or 'unknown error'}"
                )
                validation_result["is_valid"] = False
                # The error can quote the LIMIT that nlp2sql added: the SQL that failed goes with it
                if execution_validation.get("executed_sql"):
                    validation_result["executed_sql"] = execution_validation["executed_sql"]
            # After the pipeline, whatever the SQL: it survives the column retry and the repairs
            self._warn_on_change_request(question, validation_result)

            result_metadata = {
                **(response.metadata or {}),
                "intent_context": (query_context.metadata or {}).get("intent_context", {}),
                "retrieval_plan": (query_context.metadata or {}).get("retrieval_plan", {}),
                "semantic_context": (query_context.metadata or {}).get("semantic_context", {}),
                "sql_intent_plan": (query_context.metadata or {}).get("sql_intent_plan", {}),
                "relevant_tables": (query_context.metadata or {}).get("relevant_tables", []),
                "selected_examples": [example.get("metadata", {}) for example in query_context.examples],
                "repair_attempts": repair_attempts,
                "execution_validation": execution_validation,
                "token_usage": token_usage.to_metadata(),
            }

            result = {
                "sql": response.sql,
                "explanation": response.explanation if include_explanation else None,
                "confidence": response.confidence,
                "provider": response.provider,
                "database_type": database_type.value,
                # Every LLM call for this question: retries, repairs and LLM validation included
                "tokens_used": token_usage.total,
                "generation_time_ms": (datetime.now() - start_time).total_seconds() * 1000,
                "validation": validation_result,
                "rows": rows,
                "columns": columns,
                # The cap of an execution that succeeded; truncated: rows past it were not read
                "truncated": bool(executed and (execution_validation.get("result") or {}).get("truncated")),
                "row_limit": (execution_validation.get("result") or {}).get("row_limit", cap) if executed else None,
                "schema_context_length": len(schema_context),
                "examples_used": len(query_context.examples),
                "metadata": result_metadata,
            }

            if (
                self.cache
                and execution_mode == "generate_only"
                and validation_result.get("is_valid", False)
                and not self.semantic_resolution_service.is_configured
            ):
                await self.cache.set(cache_key, result)

            logger.debug("Question answered", question=question, sql=response.sql)
            logger.info(
                "SQL generated successfully",
                confidence=response.confidence,
                tokens_used=token_usage.total,
                llm_calls=token_usage.llm_calls,
                valid=validation_result.get("is_valid", False),
                execution_mode=execution_mode,
            )

            return result

        except Exception as e:
            logger.error("SQL generation failed", error=str(e), error_type=type(e).__name__)
            logger.debug("Question not answered", question=question)
            raise QueryGenerationException(f"SQL generation failed: {e!s}") from e

    async def validate_sql(self, sql: str, database_type: DatabaseType) -> dict[str, Any]:
        """Validate SQL query."""
        try:
            schema_context = await self.schema_manager.get_optimal_schema_context(
                sql, database_type, settings.max_schema_tokens
            )
            # An explicit validate() request always asks the LLM, regardless of llm_validation
            validation_result = await self._llm_validation(sql, schema_context)
            validation_result["tokens_used"] = validation_result.pop("_tokens_used", 0)
            validation_result["column_errors"] = await self._validate_column_names(sql)
            validation_result["dialect_issues"] = self._validate_dialect_rules(sql, database_type)

            if self.query_optimizer:
                analysis = await self.query_optimizer.analyze(sql)
                validation_result["analysis"] = {
                    "tables_used": analysis.tables_used,
                    "estimated_cost": analysis.estimated_cost,
                    "potential_issues": analysis.potential_issues,
                }

            return validation_result

        except Exception as e:
            logger.error("SQL validation failed", sql=sql[:100], error=str(e))
            raise ValidationException(f"SQL validation failed: {e!s}") from e

    async def get_query_suggestions(
        self, partial_question: str, database_type: DatabaseType, max_suggestions: int = 5
    ) -> list[dict[str, Any]]:
        """Get query suggestions based on partial input."""
        try:
            relevant_tables = await self.schema_manager.find_relevant_tables(
                partial_question, database_type, max_suggestions * 2
            )

            suggestions = []
            for table_name, relevance in relevant_tables:
                table_info = await self.schema_repository.get_table_info(table_name)
                suggestions.append(
                    {
                        "type": "table_exploration",
                        "text": f"Show me all data from {table_name}",
                        "relevance": relevance,
                        "table": table_name,
                        "description": f"Explore the {table_name} table",
                    }
                )

                for column in table_info.columns[:3]:
                    if any(keyword in column["name"].lower() for keyword in ["name", "title", "description"]):
                        suggestions.append(
                            {
                                "type": "column_query",
                                "text": f"Show me {column['name']} from {table_name}",
                                "relevance": relevance * 0.8,
                                "table": table_name,
                                "column": column["name"],
                                "description": f"Query {column['name']} from {table_name}",
                            }
                        )

            suggestions.sort(key=lambda item: item["relevance"], reverse=True)
            return suggestions[:max_suggestions]

        except Exception as e:
            logger.error("Failed to get query suggestions", error=str(e))
            return []

    async def explain_query(self, sql: str, database_type: DatabaseType) -> dict[str, Any]:
        """Explain what an SQL query does."""
        try:
            schema_context = await self.schema_manager.get_optimal_schema_context(
                sql, database_type, settings.max_schema_tokens
            )
            # The values of a question asked without its own: ProviderConfig, else Settings
            parameters = self._generation_parameters()
            explanation_context = QueryContext(
                question=f"Explain this SQL query: {sql}",
                database_type=database_type.value,
                schema_context=schema_context,
                examples=[],
                max_tokens=parameters.max_tokens,
                temperature=parameters.temperature,
                # Sent without READ_ONLY_RULE: it asks for no SQL to run
                metadata={EXPLAIN_SQL: True},
            )

            response = await self.ai_provider.generate_query(explanation_context)
            analysis: dict[str, Any] = {}
            if self.query_optimizer:
                analysis = await self.query_optimizer.analyze(sql)

            return {
                "explanation": response.explanation,
                "sql": sql,
                "analysis": analysis,
                "provider": response.provider,
            }

        except Exception as e:
            logger.error("Failed to explain query", sql=sql[:100], error=str(e))
            raise QueryGenerationException(f"Query explanation failed: {e!s}") from e

    async def _generate_response_pipeline(
        self,
        query_context: QueryContext,
        database_type: DatabaseType,
        execution_mode: str,
        timeout_seconds: int,
        semantic_context: SemanticContext | None = None,
        sql_intent_plan: SqlIntentPlan | None = None,
        token_usage: _TokenUsage | None = None,
        max_rows: int | None = DEFAULT_MAX_ROWS,
    ) -> tuple[QueryResponse, dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        token_usage = token_usage if token_usage is not None else _TokenUsage()
        response = await self.ai_provider.generate_query(query_context)
        token_usage.add_generation(response)
        repair_attempts: list[dict[str, Any]] = []
        # The statement_key of each query that timed out, and its error: never run again
        timed_out: dict[tuple[tuple[str, str], ...], str] = {}

        # The first answer, and each one after a retry or repair, goes through the loop only
        # if it holds a statement
        while has_statement(response.sql or "", dialect=database_type):
            validation_result = await self._validate_generated_sql(
                response.sql,
                query_context.schema_context,
                database_type,
                semantic_context=semantic_context,
                sql_intent_plan=sql_intent_plan,
                token_usage=token_usage,
            )
            execution_validation = {"enabled": execution_mode != "generate_only", "success": None}

            if validation_result["column_errors"] and not (query_context.metadata or {}).get("_column_retry"):
                logger.info("Column validation failed, retrying", errors=validation_result["column_errors"])
                query_context = self._build_column_retry_context(query_context, validation_result["column_errors"])
                response = await self.ai_provider.generate_query(query_context)
                token_usage.add_generation(response)
                repair_attempts.append(
                    {
                        "type": "column_retry",
                        "errors": validation_result["column_errors"],
                        "attempt": len(repair_attempts) + 1,
                    }
                )
                continue

            semantic_validation = validation_result.get("semantic_validation", {})
            semantic_issues = semantic_validation.get("issues", [])
            if (
                semantic_issues
                and execution_mode == "generate_validate_repair"
                and not (query_context.metadata or {}).get("_semantic_retry")
            ):
                issue_messages = [
                    issue["message"] for issue in semantic_issues if issue.get("severity", "error") == "error"
                ]
                if issue_messages:
                    logger.info("Semantic validation failed, retrying", issues=issue_messages)
                    query_context = self._build_semantic_retry_context(query_context, issue_messages)
                    response = await self.ai_provider.generate_query(query_context)
                    token_usage.add_generation(response)
                    repair_attempts.append(
                        {
                            "type": "semantic_retry",
                            "issues": issue_messages,
                            "attempt": len(repair_attempts) + 1,
                        }
                    )
                    continue

            if self.enable_query_optimization and self.query_optimizer:
                optimization_result = await self.query_optimizer.optimize(response.sql)
                response.sql = optimization_result.optimized_query
                response.metadata = response.metadata or {}
                response.metadata["optimization"] = {
                    "applied": optimization_result.optimizations_applied,
                    "improvement": optimization_result.estimated_improvement,
                }

            if execution_mode == "generate_only" or self.execution_port is None:
                return response, validation_result, execution_validation, repair_attempts

            execution_validation = await self._execute_or_repair(
                response=response,
                query_context=query_context,
                database_type=database_type,
                execution_mode=execution_mode,
                timeout_seconds=timeout_seconds,
                repair_attempts=repair_attempts,
                timed_out=timed_out,
                max_rows=max_rows,
            )
            if execution_validation.get("success", False):
                return response, validation_result, execution_validation, repair_attempts

            if execution_mode != "generate_validate_repair":
                return response, validation_result, execution_validation, repair_attempts

            if not execution_validation.get("repaired_response"):
                return response, validation_result, execution_validation, repair_attempts

            response = execution_validation["repaired_response"]
            token_usage.add_generation(response)

        # An answer with no SQL is not a query: not checked, reviewed, executed or repaired
        execution_validation = {"enabled": execution_mode != "generate_only", "success": None}
        return response, _no_query_validation(response, self.llm_validation), execution_validation, repair_attempts

    async def _execute_or_repair(
        self,
        response: QueryResponse,
        query_context: QueryContext,
        database_type: DatabaseType,
        execution_mode: str,
        timeout_seconds: int,
        repair_attempts: list[dict[str, Any]],
        timed_out: dict[tuple[tuple[str, str], ...], str] | None = None,
        max_rows: int | None = DEFAULT_MAX_ROWS,
    ) -> dict[str, Any]:
        """Execute ``response.sql`` and, in repair mode, ask the model to repair a failure.

        ``timed_out`` holds the queries of the question that timed out. SQL with the tokens of
        one of them (comments, whitespace and the case of keywords and unquoted names aside) is
        not run again, which would keep the database busy for the whole limit once more: its
        error is that timeout's.

        ``max_rows`` goes to the execution port as ``limit`` when its ``execute_readonly``
        takes one. Rows past it are cut here too, for a port that does not: it reads them all.
        The ``row_limit`` of the result is the cap the rows were cut at: a smaller ``row_limit``
        that the port returns wins, as from a repository called without ``limit``.
        """
        timed_out = timed_out if timed_out is not None else {}
        earlier_timeout = timed_out.get(statement_key(response.sql, dialect=database_type)) if timed_out else None
        if earlier_timeout is not None:
            logger.info("Repaired SQL is the SQL that timed out, not run again", sql=response.sql[:100])
            return {
                "enabled": True,
                "success": False,
                "error": f"{earlier_timeout} {_SAME_SQL_AFTER_TIMEOUT}",
                "error_category": "timeout",
                "decision": "same_sql_as_timeout",
            }
        arguments: dict[str, Any] = {"timeout_seconds": timeout_seconds}
        if _takes_limit(self.execution_port.execute_readonly):
            arguments["limit"] = max_rows
        try:
            result = await self.execution_port.execute_readonly(response.sql, **arguments)
            rows = result.get("results")
            truncated = bool(result.get("truncated", False))
            if rows is not None:
                rows, cut_here = cut_rows(list(rows), max_rows)
                truncated = truncated or cut_here
            return {
                "enabled": True,
                "success": True,
                "result": {
                    "row_count": len(rows) if rows is not None else result.get("row_count"),
                    "execution_time_ms": result.get("execution_time_ms"),
                    "truncated": truncated,
                    "row_limit": _row_limit_applied(max_rows, result.get("row_limit")),
                    "executed_sql": result.get("executed_sql", response.sql),
                },
                # Popped by generate_sql into the result: rows stay out of the metadata
                "_rows": rows,
                "_columns": result.get("columns"),
            }
        except Exception as exc:
            # The error can quote SQL the model did not write: the LIMIT a repository added
            executed_sql = _executed_sql_of(exc, response.sql)
            ran: dict[str, Any] = {"executed_sql": executed_sql} if executed_sql else {}
            if execution_mode != "generate_validate_repair" or not self.error_classifier or not self.repair_policy:
                return {"enabled": True, "success": False, "error": str(exc), **ran}

            error_info = self.error_classifier.classify(str(exc), database_type, response.sql)
            if error_info.category == "timeout":
                timed_out[statement_key(response.sql, dialect=database_type)] = error_info.message
            # The policy repairs a question's timeouts once: it is told how many were repaired
            error_info = replace(
                error_info,
                metadata={**(error_info.metadata or {}), TIMEOUTS_REPAIRED: _timeouts_repaired(repair_attempts)},
            )
            decision = self.repair_policy.decide(error_info, database_type, len(repair_attempts))
            if not decision.should_retry:
                return {
                    "enabled": True,
                    "success": False,
                    "error": error_info.message,
                    "error_category": error_info.category,
                    "decision": decision.reason,
                    **ran,
                }

            repair_context = RepairContext(
                original_question=query_context.question,
                database_type=database_type,
                previous_sql=response.sql,
                error=error_info,
                attempt=len(repair_attempts) + 1,
                schema_context=query_context.schema_context,
                examples=query_context.examples,
                metadata=query_context.metadata or {},
            )
            repaired_response = await self.query_repair_service.repair(
                question=query_context.question,
                database_type=database_type,
                schema_context=query_context.schema_context,
                examples=query_context.examples,
                repair_context=repair_context,
                max_tokens=query_context.max_tokens,
                temperature=0.0,
                metadata=query_context.metadata or {},
            )
            repair_attempts.append(
                {
                    "type": "execution_repair",
                    "attempt": repair_context.attempt,
                    "error_category": error_info.category,
                    "error": error_info.message,
                }
            )
            return {
                "enabled": True,
                "success": False,
                "error": error_info.message,
                "error_category": error_info.category,
                "decision": decision.reason,
                "repaired_response": repaired_response,
                **ran,
            }

    async def _llm_validation(self, sql: str, schema_context: str) -> dict[str, Any]:
        """The provider's review of ``sql``, held to the ``validate_query`` contract.

        A provider that raises has not approved the query: the review is reported as
        unavailable, and the question keeps its SQL.
        """
        try:
            answer = await self.ai_provider.validate_query(sql, schema_context)
        except Exception as e:
            logger.error("LLM validation failed", error=str(e), error_type=type(e).__name__)
            return validation_unavailable(str(e))
        return checked_validation(answer)

    async def _validate_generated_sql(
        self,
        sql: str,
        schema_context: str,
        database_type: DatabaseType,
        semantic_context: SemanticContext | None = None,
        sql_intent_plan: SqlIntentPlan | None = None,
        token_usage: _TokenUsage | None = None,
    ) -> dict[str, Any]:
        if self.llm_validation:
            validation_result = await self._llm_validation(sql, schema_context)
            if token_usage is not None:
                token_usage.add_validation(validation_result.pop("_tokens_used", 0))
        else:
            # The deterministic checks below (columns, dialect, semantics, read-only) decide
            validation_result = {"is_valid": True, "errors": [], "warnings": []}
        validation_result.pop("_tokens_used", None)
        validation_result["llm_validation"] = self.llm_validation
        column_errors = await self._validate_column_names(sql)
        dialect_issues = self._validate_dialect_rules(sql, database_type)
        semantic_validation = await self.semantic_validation_service.validate(sql, semantic_context, sql_intent_plan)

        validation_result["column_errors"] = column_errors
        validation_result["dialect_issues"] = dialect_issues
        validation_result["semantic_validation"] = semantic_validation.to_metadata()

        if column_errors:
            validation_result["errors"].extend(column_errors)
            validation_result["is_valid"] = False
        if dialect_issues:
            validation_result["warnings"].extend(dialect_issues)
        if semantic_validation.issues:
            validation_result["errors"].extend(issue.message for issue in semantic_validation.issues)
            validation_result["is_valid"] = False
        if semantic_validation.warnings:
            validation_result["warnings"].extend(semantic_validation.warnings)

        # Checked in every mode: generate_only results must never look valid when they write
        is_safe, safety_error = is_safe_query(sql, dialect=database_type)
        if not is_safe:
            validation_result["errors"].append(f"Not a read-only query: {safety_error}")
            validation_result["is_valid"] = False

        return validation_result

    def _warn_on_change_request(self, question: str, validation_result: dict[str, Any]) -> None:
        """Warn when the question asks to change data. ``is_valid`` does not change.

        ``change_request_warning`` holds the warning, which is also in ``warnings``, so the
        CLI and the MCP tool ``ask_database`` can show it without reading every warning.
        """
        warning = self.query_analysis_service.change_request_warning(question)
        if warning:
            validation_result["warnings"].append(warning)
            validation_result["change_request_warning"] = warning

    async def _find_relevant_examples(
        self,
        question: str,
        database_type: DatabaseType,
        retrieval_plan: Any,
        relevant_tables: Sequence[tuple[str, float]],
        semantic_context: SemanticContext | None = None,
    ) -> list[dict[str, Any]]:
        if not self.example_store:
            return []

        try:
            return await self.example_selection_service.select_examples(
                question=question,
                database_type=database_type,
                retrieval_plan=retrieval_plan,
                relevant_tables=relevant_tables,
                semantic_context=semantic_context,
            )
        except Exception as e:
            logger.warning("Failed to retrieve examples from store", error=str(e))
            return []

    async def _validate_column_names(self, sql: str) -> list[str]:
        """Validate column names in SQL against the columns of referenced tables."""
        if not self.query_validator:
            return []

        try:
            tables = await self.schema_manager.get_tables()
        except Exception:
            return []

        return await self.query_validator.validate_columns(sql, tables)

    def _validate_dialect_rules(self, sql: str, database_type: DatabaseType) -> list[str]:
        """Detect a few high-signal dialect mismatches before execution."""
        if database_type == DatabaseType.MYSQL:
            return self._mysql_dialect_issues(sql)
        if database_type != DatabaseType.REDSHIFT:
            return []

        rules = [
            (r"\bTRUNC\s*\(", "Redshift requires DATE_TRUNC instead of TRUNC(date, format)."),
            (r"\bDISTINCT\s+ON\b", "Redshift does not support DISTINCT ON; use ROW_NUMBER with QUALIFY/CTE."),
            (r"\bSTRING_AGG\s*\(", "Redshift uses LISTAGG instead of STRING_AGG."),
            (r"\bgenerate_series\s*\(", "Redshift does not support generate_series()."),
            (r"\bARRAY_AGG\s*\(", "Redshift does not support ARRAY_AGG."),
            (r"\bNOW\s*\(", "Prefer GETDATE() or CURRENT_DATE in Redshift."),
            (r"\bINTERVAL\s+'", "Prefer DATEADD() instead of INTERVAL arithmetic in Redshift."),
        ]
        issues = []
        for pattern, message in rules:
            if re.search(pattern, sql, flags=re.IGNORECASE):
                issues.append(message)
        return issues

    @staticmethod
    def _mysql_dialect_issues(sql: str) -> list[str]:
        """PostgreSQL idioms that MySQL 8.4 and MariaDB 11.4 both refuse or read differently."""
        issues = []
        # Seen before the literals are removed: the mistake is the unit inside the quotes
        if re.search(r"\bINTERVAL\s+'\s*\d+\s+[a-z]+\s*'", sql, flags=re.IGNORECASE):
            issues.append("MySQL writes INTERVAL 1 MONTH: the unit is a keyword outside the quotes.")

        # What is inside a string literal is text, not syntax
        code = re.sub(r"'(?:[^']|'')*'", "''", sql)
        rules = [
            (r"\|\|", "In MySQL || is logical OR and returns 0 or 1; concatenate with CONCAT()."),
            (r"::\s*\w", "MySQL has no :: cast; use CAST(value AS type)."),
            (r"\bILIKE\b", "MySQL has no ILIKE; LIKE already ignores case with the default collations."),
            (r"\bSTRING_AGG\s*\(", "MySQL uses GROUP_CONCAT instead of STRING_AGG."),
            (r"\bDATE_TRUNC\s*\(", "MySQL has no DATE_TRUNC; use DATE_FORMAT(), YEAR() or MONTH()."),
            (r"\bFULL\s+(?:OUTER\s+)?JOIN\b", "MySQL has no FULL OUTER JOIN; UNION a LEFT JOIN and a RIGHT JOIN."),
            (r"\bDISTINCT\s+ON\b", "MySQL does not support DISTINCT ON; use ROW_NUMBER() in a subquery."),
            (r"\bNULLS\s+(?:FIRST|LAST)\b", "MySQL has no NULLS FIRST/LAST; use ORDER BY col IS NULL, col."),
            (r"\bFILTER\s*\(\s*WHERE\b", "MySQL has no FILTER (WHERE ...); use SUM(CASE WHEN ... END)."),
            (r"\bgenerate_series\s*\(", "MySQL does not support generate_series()."),
        ]
        for pattern, message in rules:
            if re.search(pattern, code, flags=re.IGNORECASE):
                issues.append(message)
        return issues

    def _build_column_retry_context(self, query_context: QueryContext, column_errors: list[str]) -> QueryContext:
        return QueryContext(
            question=(
                f"{query_context.question}\n\n"
                f"COLUMN ERRORS in previous attempt: {'; '.join(column_errors)}\n"
                "Fix the SQL using ONLY exact column names from the schema."
            ),
            database_type=query_context.database_type,
            schema_context=query_context.schema_context,
            examples=query_context.examples,
            max_tokens=query_context.max_tokens,
            temperature=0.0,
            metadata={**(query_context.metadata or {}), "_column_retry": True},
        )

    def _build_semantic_retry_context(self, query_context: QueryContext, semantic_issues: list[str]) -> QueryContext:
        return QueryContext(
            question=(
                f"{query_context.question}\n\n"
                f"SEMANTIC ISSUES in previous attempt: {'; '.join(semantic_issues)}\n"
                "Regenerate the SQL using the business context, required filters, preferred tables, and avoid rules."
            ),
            database_type=query_context.database_type,
            schema_context=query_context.schema_context,
            examples=query_context.examples,
            max_tokens=query_context.max_tokens,
            temperature=0.0,
            metadata={**(query_context.metadata or {}), "_semantic_retry": True},
        )

    def _semantic_signature(self, semantic_context: SemanticContext | None) -> str:
        if semantic_context is None or semantic_context.is_empty():
            return "no-semantic-context"
        payload = json.dumps(asdict(semantic_context), sort_keys=True, default=str)
        return hashlib.md5(payload.encode()).hexdigest()

    async def get_service_stats(self) -> dict[str, Any]:
        """Get service statistics."""
        stats = {
            "provider": self.ai_provider.provider_type.value,
            "provider_context_size": self.ai_provider.get_max_context_size(),
            "cache_enabled": self.cache is not None,
            "optimizer_enabled": self.query_optimizer is not None,
            "execution_port_enabled": self.execution_port is not None,
            "timestamp": datetime.now().isoformat(),
        }

        if self.cache:
            cache_stats = await self.cache.get_stats()
            stats["cache_stats"] = cache_stats

        return stats
