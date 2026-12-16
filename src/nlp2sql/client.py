"""High-level Pythonic client for nlp2sql.

Usage::

    import nlp2sql

    nlp = await nlp2sql.connect(
        "postgresql://user:pass@localhost/mydb",
        provider=ProviderConfig(provider="openai", api_key=key),
    )
    result = await nlp.ask("How many users signed up last month?")
    print(result.sql)
"""

from typing import Any, Optional

from .core.entities import DatabaseType, SemanticContext
from .core.provider_config import ProviderConfig
from .core.result import QueryResult
from .core.row_limit import NOT_GIVEN, _NotGiven, check_max_rows
from .core.runtime import ExecutionHooks, ExecutionMode, SemanticHooks
from .factories import RepositoryFactory
from .ports.ai_provider import AIProviderPort
from .ports.embedding_provider import EmbeddingProviderPort
from .ports.error_classifier import ErrorClassifierPort
from .ports.example_repository import ExampleRepositoryPort
from .ports.query_execution import QueryExecutionPort
from .ports.repair_policy import RepairPolicyPort
from .ports.semantic_resolver import SemanticResolverPort
from .ports.semantic_validator import SemanticValidatorPort
from .services.query_service import QueryGenerationService
from .utils.logger import get_logger

logger = get_logger(__name__)


class NLP2SQL:
    """Pythonic wrapper around QueryGenerationService.

    Stores database_type at construction time so callers don't have to
    repeat it on every ``ask()`` call.
    """

    def __init__(
        self,
        service: QueryGenerationService,
        database_type: DatabaseType,
        semantic_context: SemanticContext | None = None,
        *,
        max_rows: int | _NotGiven | None = NOT_GIVEN,
    ) -> None:
        self._service = service
        self._database_type = database_type
        self._semantic_context = semantic_context
        # Not given: each question takes NLP2SQL_MAX_ROWS, else 1000, unless ask() gives one
        self._max_rows = max_rows if max_rows is NOT_GIVEN else check_max_rows(max_rows)

    # ------------------------------------------------------------------
    # DSL methods
    # ------------------------------------------------------------------

    async def ask(
        self,
        question: str,
        *,
        explain: bool = True,
        execution_mode: ExecutionMode | str | None = None,
        validate: bool = False,
        repair: bool = False,
        timeout_seconds: int = 30,
        semantic_context: SemanticContext | None = None,
        max_rows: int | _NotGiven | None = NOT_GIVEN,
    ) -> QueryResult:
        """Convert a natural language question to SQL.

        Args:
            question: Plain-English question about the database.
            explain: Whether to include an explanation of the SQL.
            max_rows: Most rows to keep when the SQL runs (``validate=True`` or
                ``repair=True``). Not given: the ``max_rows`` of ``connect()``, else
                ``NLP2SQL_MAX_ROWS``, else 1000. None keeps every row and runs the SQL as
                written. ``result.truncated`` says when the query had more rows; they were
                not read.

        Returns:
            A ``QueryResult`` with ``.sql``, ``.confidence``, ``.explanation``, etc.

        Raises:
            TypeError: If ``max_rows`` is not a whole number or None, before the model is called.
            ValueError: If ``max_rows`` is below 1, likewise.
        """
        resolved = self._max_rows if max_rows is NOT_GIVEN else max_rows
        # Left out when nobody gave one: the service reads NLP2SQL_MAX_ROWS
        options: dict[str, Any] = {} if resolved is NOT_GIVEN else {"max_rows": check_max_rows(resolved)}
        raw = await self._service.generate_sql(
            question=question,
            database_type=self._database_type,
            include_explanation=explain,
            execution_mode=self._resolve_execution_mode(execution_mode, validate=validate, repair=repair),
            timeout_seconds=timeout_seconds,
            semantic_context=semantic_context or self._semantic_context,
            **options,
        )
        return QueryResult.from_dict(raw)

    def _resolve_execution_mode(
        self,
        execution_mode: ExecutionMode | str | None,
        *,
        validate: bool,
        repair: bool,
    ) -> str:
        if execution_mode is not None:
            return execution_mode.value if isinstance(execution_mode, ExecutionMode) else execution_mode
        if repair:
            return ExecutionMode.GENERATE_VALIDATE_REPAIR.value
        if validate:
            return ExecutionMode.GENERATE_AND_VALIDATE.value
        return ExecutionMode.GENERATE_ONLY.value

    async def validate(self, sql: str) -> dict[str, Any]:
        """Validate a SQL query against the loaded schema."""
        return await self._service.validate_sql(sql, self._database_type)

    async def explain(self, sql: str) -> dict[str, Any]:
        """Explain what a SQL query does in plain English."""
        return await self._service.explain_query(sql, self._database_type)

    async def suggest(self, partial: str, *, limit: int = 5) -> list[dict[str, Any]]:
        """Get query suggestions from a partial question."""
        return await self._service.get_query_suggestions(partial, self._database_type, limit)

    async def get_stats(self) -> dict[str, Any]:
        """Service statistics: provider, its context size and which components are enabled."""
        return await self._service.get_service_stats()

    @property
    def stats(self) -> dict[str, Any]:
        """``get_stats()`` for synchronous code.

        Raises:
            RuntimeError: Inside a running event loop; use ``await nlp.get_stats()`` there.
        """
        import asyncio

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.get_stats())
        raise RuntimeError("NLP2SQL.stats cannot run inside an event loop; use `await nlp.get_stats()`")


# ------------------------------------------------------------------
# Factory — the ``connect()`` function
# ------------------------------------------------------------------


def _resolve_embedding_provider(
    provider: ProviderConfig | AIProviderPort | None,
    embedding_provider: Optional[EmbeddingProviderPort],
    embedding_provider_type: Optional[str],
) -> Optional[EmbeddingProviderPort]:
    """Pick the embedding provider ``connect()`` uses for schema search and examples.

    An explicit instance or type always wins. Otherwise chat on OpenAI itself reuses its
    API key for OpenAI embeddings, and any other setup uses local embeddings when
    sentence-transformers is installed, or no embeddings when it is not: another provider,
    another endpoint (``base_url``) or a ready provider. A key given for another endpoint
    is never sent to OpenAI. The chat provider name is never used as an embedding type:
    Anthropic and Gemini have no embedding adapter.
    """
    from . import create_embedding_provider

    if embedding_provider is not None:
        return embedding_provider

    openai_config = provider if isinstance(provider, ProviderConfig) and provider.targets_openai else None
    openai_key = openai_config.api_key if openai_config is not None else None
    if embedding_provider_type is not None:
        return create_embedding_provider(
            provider=embedding_provider_type,
            api_key=openai_key if embedding_provider_type == "openai" else None,
        )
    if openai_config is not None:
        return create_embedding_provider(provider="openai", api_key=openai_key)
    try:
        return create_embedding_provider(provider="local")
    except ImportError:
        # create_and_initialize_service logs that table matching falls back to text search
        return None


async def connect(
    database_url: str,
    *,
    provider: ProviderConfig | AIProviderPort | None = None,
    schema: str = "public",
    database_type: Optional[DatabaseType] = None,
    schema_filters: Optional[dict[str, Any]] = None,
    embedding_provider: Optional[EmbeddingProviderPort] = None,
    embedding_provider_type: Optional[str] = None,
    examples: Optional[ExampleRepositoryPort | list[dict[str, Any]]] = None,
    hooks: ExecutionHooks | None = None,
    semantic_hooks: SemanticHooks | None = None,
    execution_port: Optional[QueryExecutionPort] = None,
    error_classifier: Optional[ErrorClassifierPort] = None,
    repair_policy: Optional[RepairPolicyPort] = None,
    semantic_resolver: Optional[SemanticResolverPort] = None,
    semantic_validator: Optional[SemanticValidatorPort] = None,
    semantic_context: SemanticContext | None = None,
    llm_validation: Optional[bool] = None,
    max_rows: int | _NotGiven | None = NOT_GIVEN,
) -> NLP2SQL:
    """Connect to a database and return a ready-to-use NLP2SQL client.

    This is the recommended entry point for the library.

    Args:
        database_url: Database connection URL (postgresql://, redshift://, etc.)
        provider: AI provider: a ``ProviderConfig``, or a ready provider such as
            ``OpenAIAdapter(client=...)``. If None, falls back to env vars.
        schema: Database schema name (default: ``"public"``).
        database_type: Database type. Auto-detected from URL if None.
        schema_filters: Optional filters (include_schemas, exclude_tables, etc.)
        embedding_provider: Pre-built embedding provider instance.
        embedding_provider_type: Embedding provider to auto-create (``"local"`` or ``"openai"``).
            If neither this nor ``embedding_provider`` is given, OpenAI chat uses OpenAI
            embeddings with the same API key. Any other setup uses local embeddings when
            ``nlp2sql[embeddings-local]`` is installed, or no embeddings otherwise: another
            provider, another endpoint (``ProviderConfig(base_url=...)``) or a ready provider.
            A key given for another endpoint is never sent to OpenAI.
        examples: Few-shot examples. Can be:
            - A list of dicts ``[{"question": ..., "sql": ..., "database_type": ...}]``
              (auto-creates an ExampleStore with the same embedding provider; ignored with a
              warning when no embedding provider is available)
            - A pre-built ``ExampleRepositoryPort`` instance
        hooks: Grouped execution hooks for validation/repair in the public DSL.
        semantic_hooks: Grouped semantic hooks for business-aware retrieval and validation.
        llm_validation: Also ask the LLM to review each generated query, a second call per
            question. If None, uses ``NLP2SQL_LLM_VALIDATION`` (default: off). Column, dialect,
            semantic and read-only checks always run, and execution modes validate against the
            database.
        max_rows: Most rows ``ask()`` keeps when it runs a query (``validate=True``): at
            most ``max_rows + 1`` rows are read, and ``result.truncated`` says when there
            were more. If not given, uses ``NLP2SQL_MAX_ROWS`` (default: 1000). None keeps
            every row and runs the SQL as written. ``ask(max_rows=...)`` overrides it for
            one question.

    Returns:
        An initialized ``NLP2SQL`` client ready for ``ask()`` calls.

    Raises:
        TypeError: If ``provider`` is neither a ``ProviderConfig`` nor an AI provider, or
            ``max_rows`` is not a whole number or None. Raised before anything connects.
        ValueError: If ``max_rows`` is below 1, likewise.
        SchemaNotFoundException: If ``schema`` does not exist; the message names the
            schemas that do. Raised before the AI provider is called and, with the
            built-in adapters, before anything is embedded, indexed or cached (with a
            registered repository class, few-shot ``examples`` are embedded first). It is
            a SchemaException and a QueryGenerationException.
        SchemaException: If ``schema`` leaves no table to ask about: it has none, or
            ``schema_filters`` remove them all.
        QueryGenerationException: If the database cannot be reached ("Service
            initialization failed: ..."), with the repository's SchemaException as its
            cause.

        The configuration is read before the database is reached, as in 0.2.3: a
        database URL that cannot be read, a missing key or an SDK that is not installed
        raises what it raised then.

    Example::

        nlp = await nlp2sql.connect(
            "redshift://user:pass@host:5439/dev",
            provider=ProviderConfig(provider="openai", api_key=key),
            schema="dwh_data_share_llm",
            examples=[
                {"question": "Total sales?", "sql": "SELECT SUM(sales) FROM orders", "database_type": "redshift"},
            ],
        )
        result = await nlp.ask("Total sales by store last month")
        print(result.sql)
    """
    from . import _check_schema, _resolve_ai_provider, create_and_initialize_service
    from .schema.example_store import ExampleStore

    if provider is not None and not isinstance(provider, (ProviderConfig, AIProviderPort)):
        msg = f"provider must be a ProviderConfig or an AI provider (AIProviderPort), not {type(provider).__name__}"
        raise TypeError(msg)
    if max_rows is not NOT_GIVEN:
        max_rows = check_max_rows(max_rows)

    # Auto-detect database type from URL if not provided
    if database_type is None:
        database_type = RepositoryFactory.detect_database_type(database_url)

    # One embedding provider serves both schema search and few-shot examples
    embedding_provider = _resolve_embedding_provider(provider, embedding_provider, embedding_provider_type)

    # A ready provider goes in as it is; a ProviderConfig, or None, is built by the factory
    provider_args: dict[str, Any] = (
        {"ai_provider": provider} if isinstance(provider, AIProviderPort) else {"provider_config": provider}
    )

    # Auto-create ExampleStore from a plain list of dicts
    example_store: Optional[ExampleRepositoryPort] = None
    if isinstance(examples, list):
        if embedding_provider is not None:
            # The examples are embedded and indexed on disk here, maybe by a paid provider.
            # First, in create_and_initialize_service()'s order: a database URL that cannot
            # be read, then a provider that cannot be built, fail before the database is
            # reached, as in 0.2.3 (building them calls nothing); then, with the built-in
            # adapters, a schema with no table to ask about
            ai_provider = provider_args.get("ai_provider", "openai")
            await _check_schema(
                database_url,
                schema,
                database_type,
                lambda: _resolve_ai_provider(ai_provider, None, None, provider_args.get("provider_config")),
            )
            example_store = ExampleStore(
                embedding_provider=embedding_provider,
                database_url=database_url,
                schema_name=schema,
            )
            await example_store.add_examples(examples)
            logger.info("Examples loaded via connect()", count=len(examples))
        else:
            logger.warning(
                "Few-shot examples ignored: no embedding provider is available. "
                "Install nlp2sql[embeddings-local] or pass embedding_provider_type='openai'.",
                count=len(examples),
            )
    elif examples is not None:
        # Already an ExampleRepositoryPort instance
        example_store = examples

    if hooks is not None:
        execution_port = execution_port or hooks.execution_port
        error_classifier = error_classifier or hooks.error_classifier
        repair_policy = repair_policy or hooks.repair_policy
    if semantic_hooks is not None:
        semantic_resolver = semantic_resolver or semantic_hooks.semantic_resolver
        semantic_validator = semantic_validator or semantic_hooks.semantic_validator
        semantic_context = semantic_context or semantic_hooks.semantic_context

    service = await create_and_initialize_service(
        database_url=database_url,
        database_type=database_type,
        schema_name=schema,
        schema_filters=schema_filters,
        embedding_provider=embedding_provider,
        example_store=example_store,
        **provider_args,
        execution_port=execution_port,
        error_classifier=error_classifier,
        repair_policy=repair_policy,
        semantic_resolver=semantic_resolver,
        semantic_validator=semantic_validator,
        llm_validation=llm_validation,
    )

    return NLP2SQL(service=service, database_type=database_type, semantic_context=semantic_context, max_rows=max_rows)
