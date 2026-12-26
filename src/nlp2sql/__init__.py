"""nlp2sql - Natural Language to SQL converter with multiple AI providers."""

import logging as _logging
from typing import TYPE_CHECKING, Any, Optional

from .adapters.openai_adapter import OpenAIAdapter
from .adapters.postgres_repository import PostgreSQLRepository
from .adapters.redshift_adapter import RedshiftRepository
from .adapters.default_error_classifier import DefaultErrorClassifier
from .adapters.default_repair_policy import DefaultRepairPolicy
from .adapters.dict_semantic_resolver import DictSemanticResolver
from .adapters.file_semantic_resolver import FileSemanticResolver
from .adapters.noop_semantic_resolver import NoOpSemanticResolver
from .adapters.noop_semantic_validator import NoOpSemanticValidator
from .adapters.schema_repository_execution_adapter import SchemaRepositoryExecutionAdapter
from .config.settings import settings
from .client import NLP2SQL, connect
from .core.entities import (
    CanonicalQueryPattern,
    DatabaseType,
    DimensionDefinition,
    DomainRule,
    MetricDefinition,
    Query,
    SQLQuery,
    SemanticContext,
    SemanticEntityMapping,
    SemanticIssue,
    SemanticValidationResult,
    SqlIntentPlan,
)
from .core.provider_config import ProviderConfig
from .core.result import QueryResult
from .core.runtime import ExecutionHooks, ExecutionMode, SemanticHooks
from .exceptions import *
from .exceptions import QueryGenerationException, SchemaException, SchemaNotFoundException
from .factories import RepositoryFactory
from .ports.ai_provider import AIProviderPort
from .ports.cache import CachePort
from .ports.embedding_provider import EmbeddingProviderPort
from .ports.example_repository import ExampleRepositoryPort
from .ports.error_classifier import ErrorClassifierPort
from .ports.query_execution import QueryExecutionPort
from .ports.query_validator import QueryValidatorPort
from .ports.repair_policy import RepairPolicyPort
from .ports.schema_repository import SchemaRepositoryPort
from .ports.semantic_resolver import SemanticResolverPort
from .ports.semantic_validator import SemanticValidatorPort
from .ports.query_optimizer import QueryOptimizerPort
from .ports.schema_strategy import SchemaStrategyPort
from .schema.example_store import ExampleStore
from .schema.manager import record_tables_refresh, tables_refresh_due
from .services.query_service import QueryGenerationService
from .utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from .ports.schema_repository import TableInfo

__version__ = "0.2.6"

# Silent unless the application configures logging (the logging HOWTO's advice for libraries)
_logging.getLogger(__name__).addHandler(_logging.NullHandler())
__author__ = "Luis Carbonel"
__email__ = "devhighlevel@gmail.com"

__all__ = [
    # DSL (recommended API)
    "connect",
    "NLP2SQL",
    "QueryResult",
    "ExecutionHooks",
    "ExecutionMode",
    "SemanticHooks",
    # Main service (advanced)
    "QueryGenerationService",
    # Legacy helpers (still work, prefer connect())
    "create_query_service",
    "create_and_initialize_service",
    "generate_sql_from_db",
    "create_ai_provider",
    "create_embedding_provider",
    "create_repository",
    # Factory
    "RepositoryFactory",
    # Adapters
    "OpenAIAdapter",
    "PostgreSQLRepository",
    "RedshiftRepository",
    # Core entities
    "DatabaseType",
    "ProviderConfig",
    "Query",
    "SQLQuery",
    "SemanticContext",
    "SemanticEntityMapping",
    "MetricDefinition",
    "DimensionDefinition",
    "DomainRule",
    "CanonicalQueryPattern",
    "SqlIntentPlan",
    "SemanticIssue",
    "SemanticValidationResult",
    # Ports (all of them are also in nlp2sql.ports)
    "AIProviderPort",
    "SchemaRepositoryPort",
    "SchemaStrategyPort",
    "CachePort",
    "QueryOptimizerPort",
    # Embedding Provider
    "EmbeddingProviderPort",
    # Example Repository
    "ExampleRepositoryPort",
    "ExampleStore",
    "QueryExecutionPort",
    "ErrorClassifierPort",
    "RepairPolicyPort",
    "SemanticResolverPort",
    "SemanticValidatorPort",
    # Query Validation
    "QueryValidatorPort",
    "SchemaRepositoryExecutionAdapter",
    "DefaultErrorClassifier",
    "DefaultRepairPolicy",
    "NoOpSemanticResolver",
    "NoOpSemanticValidator",
    "DictSemanticResolver",
    "FileSemanticResolver",
    # Configuration
    "settings",
    # Exceptions
    "NLP2SQLException",
    "SchemaException",
    "SchemaNotFoundException",
    "ProviderException",
    "ProviderAuthenticationError",
    "ProviderRequestError",
    "ProviderRateLimitError",
    "ProviderUnavailableError",
    "ProviderResponseFormatError",
    "TokenLimitException",
    "QueryGenerationException",
    "OptimizationException",
    "CacheException",
    "ValidationException",
    "ConfigurationException",
    "SecurityException",
]


def create_embedding_provider(
    provider: Optional[str] = None,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
) -> EmbeddingProviderPort:
    """
    Create an embedding provider instance.

    Args:
        provider: Embedding provider type ('local', 'openai'). Required.
        model: Model name (for local provider, default from settings)
        api_key: API key (for OpenAI provider, default from settings)

    Returns:
        EmbeddingProviderPort instance

    Raises:
        ValueError: If provider is None or not supported
        ImportError: If required dependencies are not installed

    Example:
        # Using local embeddings (requires sentence-transformers)
        provider = create_embedding_provider(provider="local")

        # Using OpenAI embeddings
        provider = create_embedding_provider(provider="openai", api_key="sk-...")
    """
    if provider is None:
        raise ValueError(
            "Embedding provider must be explicitly specified. "
            "Available options: 'local' (requires pip install nlp2sql[embeddings-local]) "
            "or 'openai' (requires OPENAI_API_KEY)"
        )

    if provider == "local":
        from .adapters.local_embedding_adapter import LocalEmbeddingAdapter

        model_name = model or settings.embedding_model
        return LocalEmbeddingAdapter(model_name=model_name)

    if provider == "openai":
        from .adapters.openai_embedding_adapter import OpenAIEmbeddingAdapter

        api_key = api_key or settings.openai_api_key
        model_name = model or settings.openai_embedding_model
        return OpenAIEmbeddingAdapter(api_key=api_key, model=model_name)

    available_providers = ["local", "openai"]
    raise ValueError(f"Unknown embedding provider: {provider}. Available providers: {available_providers}")


def create_ai_provider(provider_config: ProviderConfig) -> AIProviderPort:
    """Create the AI provider adapter for ``provider_config``.

    Builds only the adapter: no database connection, embedding model or cache directory,
    so it is cheap enough to check a provider and API key. Fields left as None use the
    adapter's defaults.

    Raises:
        ImportError: If the provider's SDK is not installed (``pip install nlp2sql[anthropic]``
            or ``nlp2sql[gemini]``).

    Example:
        provider = create_ai_provider(ProviderConfig(provider="anthropic", api_key=key))

        # A local model served by Ollama, through its OpenAI-compatible API
        provider = create_ai_provider(
            ProviderConfig(provider="openai", base_url="http://localhost:11434/v1", model="llama3.2")
        )
    """
    adapter_kwargs: dict[str, Any] = {"api_key": provider_config.api_key}
    for field_name in ("model", "temperature", "max_tokens"):
        value = getattr(provider_config, field_name)
        if value is not None:
            adapter_kwargs[field_name] = value

    if provider_config.provider == "openai":
        return OpenAIAdapter(**adapter_kwargs, base_url=provider_config.base_url)
    if provider_config.provider == "anthropic":
        from .adapters.anthropic_adapter import AnthropicAdapter

        return AnthropicAdapter(**adapter_kwargs)
    if provider_config.provider == "gemini":
        from .adapters.gemini_adapter import GeminiAdapter

        return GeminiAdapter(**adapter_kwargs)
    available_providers = sorted(ProviderConfig.SUPPORTED_PROVIDERS)
    raise NotImplementedError(
        f"AI provider '{provider_config.provider}' not supported. Available: {available_providers}"
    )


def _resolve_ai_provider(
    ai_provider: str | AIProviderPort,
    api_key: str | None,
    model: str | None,
    provider_config: ProviderConfig | None,
) -> tuple[AIProviderPort, ProviderConfig | None]:
    """The AI provider of a service, and the config it was built from (None for a ready one).

    ``ai_provider`` is a ready provider, or a name. A name is read, with ``api_key`` and
    ``model``, only when there is no ``provider_config``.
    """
    if isinstance(ai_provider, AIProviderPort):
        if provider_config is not None or api_key or model:
            raise ValueError(
                "Pass a ready AI provider, or provider_config, or a provider name with api_key and model: "
                "a ready provider has its own key and model"
            )
        return ai_provider, None
    if provider_config is None:
        if ai_provider not in ProviderConfig.SUPPORTED_PROVIDERS:
            available_providers = sorted(ProviderConfig.SUPPORTED_PROVIDERS)
            raise NotImplementedError(f"AI provider '{ai_provider}' not supported. Available: {available_providers}")
        provider_config = ProviderConfig(provider=ai_provider, api_key=api_key, model=model)
    return create_ai_provider(provider_config), provider_config


# The embedding provider type of no embeddings, which the CLI passes for --embedding-provider
# none. Accepted by create_and_initialize_service(), not documented: create_embedding_provider()
# still raises ValueError for it
_NO_EMBEDDINGS = "none"


def _service_embedding_provider(
    embedding_provider: EmbeddingProviderPort | None,
    embedding_provider_type: str | None,
    provider_config: ProviderConfig | None,
) -> EmbeddingProviderPort | None:
    """The embedding provider of a new service; creating it calls nothing.

    The one given, else one of ``embedding_provider_type`` (raises if it cannot be created),
    else the local one when it is installed, else None. ``"none"``, the value of the CLI's
    ``--embedding-provider none``, is no embeddings: None, even when the local provider is
    installed. ``provider_config`` is the AI provider's config, None for a ready provider.
    """
    if embedding_provider is not None:
        return embedding_provider
    if embedding_provider_type == _NO_EMBEDDINGS:
        # Table matching uses text search only, as on an install without sentence-transformers
        return None
    if embedding_provider_type is not None:
        # Explicit provider requested - raise error if dependencies missing
        # Reuse the chat key only when it is a key for OpenAI itself: one given for another
        # endpoint (base_url), or held by a ready provider, is never sent to OpenAI
        reuse_chat_key = (
            embedding_provider_type == "openai" and provider_config is not None and provider_config.targets_openai
        )
        return create_embedding_provider(
            provider=embedding_provider_type,
            api_key=provider_config.api_key if reuse_chat_key else None,
        )
    # No explicit provider - try local silently, fallback to None if deps missing
    try:
        from .adapters.local_embedding_adapter import LocalEmbeddingAdapter

        return LocalEmbeddingAdapter()
    except ImportError:
        # sentence-transformers not installed - continue without embeddings
        get_logger(__name__).info(
            "Local embedding provider not available (sentence-transformers not installed). "
            "Table matching will use text-based methods only. For better accuracy, install with: "
            "pip install nlp2sql[embeddings-local]"
        )
        return None


async def create_repository(
    database_url: str,
    schema_name: str = "public",
    database_type: Optional[DatabaseType] = None,
) -> SchemaRepositoryPort:
    """Create and initialize a schema repository instance.

    This is a convenience function that creates the repository and initializes
    it in one step, ready for immediate use.

    Args:
        database_url: Database connection URL
        schema_name: Database schema name (default: 'public')
        database_type: Type of database. If None, auto-detected from URL.

    Returns:
        Initialized SchemaRepositoryPort instance ready for queries

    Raises:
        NotImplementedError: If the database type is not supported

    Example:
        repo = await create_repository("postgresql://user:pass@localhost/db")
        tables = await repo.get_tables()
    """
    return await RepositoryFactory.create_and_initialize(database_url, schema_name, database_type)


def create_query_service(
    database_url: str,
    ai_provider: str | AIProviderPort = "openai",
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    database_type: DatabaseType | None = None,
    schema_filters: dict[str, Any] | None = None,
    embedding_provider: EmbeddingProviderPort | None = None,
    embedding_provider_type: Optional[str] = None,
    schema_name: str = "public",
    example_store: ExampleRepositoryPort | None = None,
    execution_port: QueryExecutionPort | None = None,
    error_classifier: ErrorClassifierPort | None = None,
    repair_policy: RepairPolicyPort | None = None,
    semantic_resolver: SemanticResolverPort | None = None,
    semantic_validator: SemanticValidatorPort | None = None,
    *,
    provider_config: Optional[ProviderConfig] = None,
    llm_validation: Optional[bool] = None,
) -> QueryGenerationService:
    """
    Create a configured query service instance.

    Args:
        database_url: Database connection URL
        ai_provider: AI provider to use: a name ('openai', 'anthropic', 'gemini'), or a ready
            provider such as ``OpenAIAdapter(client=...)``. A ready provider has its own key
            and model, so it cannot be combined with api_key, model or provider_config.
        api_key: API key for the AI provider
        model: Optional model name for the AI provider (e.g., 'gpt-5.6-luna', 'claude-sonnet-5',
            'gemini-3.6-flash'). If None, uses the provider's default model.
        database_type: Type of database. If None, detected from the URL scheme.
        schema_filters: Optional filters to limit schema scope
        embedding_provider: Optional embedding provider instance
        embedding_provider_type: Optional embedding provider type ('local', 'openai') to auto-create.
            If None (default), no embedding provider is created (embeddings are optional).
        schema_name: Database schema name (default: 'public')
        example_store: Optional pre-loaded few-shot examples for better SQL generation
        provider_config: Optional ProviderConfig for full control over provider settings
            (model, temperature, max_tokens, base_url). When given, the ai_provider name,
            api_key and model arguments are not read.
        llm_validation: Also ask the LLM to review each generated query (a second call per
            question). If None, uses NLP2SQL_LLM_VALIDATION (default: off).

    Returns:
        Configured QueryGenerationService instance

    Note:
        Embedding providers are optional. The service works without them but may have
        reduced accuracy for table selection. To enable embeddings, either:
        - Pass embedding_provider_type='local' (requires pip install nlp2sql[embeddings-local])
        - Pass embedding_provider_type='openai' (uses OpenAI embeddings API)
        - Pass a custom embedding_provider instance

        OpenAI embeddings reuse the chat key only when chat goes to OpenAI itself. A key given
        for another endpoint (``base_url``), or held by a ready provider, is not sent to
        OpenAI: those embeddings use OPENAI_API_KEY.

    Raises:
        ValueError: If a ready provider is combined with api_key, model or provider_config.
    """
    # Create repository using factory
    database_type = database_type or RepositoryFactory.detect_database_type(database_url)
    repository = RepositoryFactory.create(database_url, schema_name, database_type)
    return _build_query_service(
        repository,
        ai_provider,
        api_key,
        model,
        schema_filters,
        embedding_provider,
        embedding_provider_type,
        schema_name,
        example_store,
        execution_port,
        error_classifier,
        repair_policy,
        semantic_resolver,
        semantic_validator,
        database_type=database_type,
        provider_config=provider_config,
        llm_validation=llm_validation,
    )


def _build_query_service(  # noqa: PLR0913, PLR0917 — the arguments of create_query_service()
    repository: SchemaRepositoryPort,
    ai_provider: str | AIProviderPort,
    api_key: str | None,
    model: str | None,
    schema_filters: dict[str, Any] | None,
    embedding_provider: EmbeddingProviderPort | None,
    embedding_provider_type: str | None,
    schema_name: str,
    example_store: ExampleRepositoryPort | None,
    execution_port: QueryExecutionPort | None,
    error_classifier: ErrorClassifierPort | None,
    repair_policy: RepairPolicyPort | None,
    semantic_resolver: SemanticResolverPort | None,
    semantic_validator: SemanticValidatorPort | None,
    *,
    database_type: DatabaseType,
    provider_config: ProviderConfig | None,
    llm_validation: bool | None,
    resolved: tuple[AIProviderPort, ProviderConfig | None, EmbeddingProviderPort | None] | None = None,
) -> QueryGenerationService:
    """The service of create_query_service(), on a repository the caller built.

    create_and_initialize_service() passes one it has already initialized, with the AI
    provider, its config and the embedding provider it resolved before it reached the
    database (``resolved``).
    """
    if resolved is None:
        # A ready provider, a ProviderConfig, or a name with api_key and model
        provider, provider_config = _resolve_ai_provider(ai_provider, api_key, model, provider_config)
        embedding_provider = _service_embedding_provider(embedding_provider, embedding_provider_type, provider_config)
    else:
        provider, provider_config, embedding_provider = resolved

    # Create query validator (default: the check of the column names)
    from .adapters.regex_query_validator import RegexQueryValidator

    query_validator = RegexQueryValidator(database_type)

    # Create service
    if execution_port is None:
        execution_port = SchemaRepositoryExecutionAdapter(repository)
    if error_classifier is None:
        error_classifier = DefaultErrorClassifier()
    if repair_policy is None:
        repair_policy = DefaultRepairPolicy(max_attempts=settings.retry_attempts)

    return QueryGenerationService(
        ai_provider=provider,
        schema_repository=repository,
        schema_filters=schema_filters,
        embedding_provider=embedding_provider,
        schema_name=schema_name,
        example_store=example_store,
        query_validator=query_validator,
        execution_port=execution_port,
        error_classifier=error_classifier,
        repair_policy=repair_policy,
        semantic_resolver=semantic_resolver,
        semantic_validator=semantic_validator,
        llm_validation=llm_validation,
    )


async def create_and_initialize_service(
    database_url: str,
    ai_provider: str | AIProviderPort = "openai",
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    database_type: DatabaseType | None = None,
    schema_filters: dict[str, Any] | None = None,
    embedding_provider: EmbeddingProviderPort | None = None,
    embedding_provider_type: Optional[str] = None,
    schema_name: str = "public",
    example_store: ExampleRepositoryPort | None = None,
    execution_port: QueryExecutionPort | None = None,
    error_classifier: ErrorClassifierPort | None = None,
    repair_policy: RepairPolicyPort | None = None,
    semantic_resolver: SemanticResolverPort | None = None,
    semantic_validator: SemanticValidatorPort | None = None,
    *,
    provider_config: Optional[ProviderConfig] = None,
    llm_validation: Optional[bool] = None,
) -> QueryGenerationService:
    """
    Create and initialize a query service with automatic schema loading.

    This is a convenience function that creates the service and loads the schema
    in one step, ready for immediate use.

    Args:
        database_url: Database connection URL
        ai_provider: AI provider to use: a name ('openai', 'anthropic', 'gemini'), or a ready
            provider such as ``OpenAIAdapter(client=...)``
        api_key: API key for the AI provider
        model: Optional model name for the AI provider (e.g., 'gpt-5.6-luna', 'claude-sonnet-5').
            If None, uses the provider's default model.
        database_type: Type of database. If None, detected from the URL scheme.
        schema_filters: Optional filters to limit schema scope
        embedding_provider: Optional embedding provider instance
        embedding_provider_type: Optional embedding provider type ('local', 'openai') to auto-create
        schema_name: Database schema name (default: 'public')
        example_store: Optional pre-loaded few-shot examples for better SQL generation
        provider_config: Optional ProviderConfig for full control over provider settings
        llm_validation: Also ask the LLM to review each generated query. If None, uses
            NLP2SQL_LLM_VALIDATION (default: off).

    Returns:
        Initialized QueryGenerationService ready for queries

    Raises:
        SchemaNotFoundException: If the schema does not exist; the message names the
            schemas that do. Raised before the AI provider is called, and before anything
            is indexed or cached. It is a SchemaException and a QueryGenerationException.
        SchemaException: If the schema leaves no table to ask about: it has none, or
            ``schema_filters`` remove them all.
        QueryGenerationException: If the database cannot be reached ("Service
            initialization failed: ..."), with the repository's SchemaException as its
            cause.

        The configuration is read before the database is reached, in 0.2.3's order: a
        database URL that cannot be read, a missing key or SDK, an unknown provider, a
        misused argument or an embedding provider that cannot be created raises what it
        raised then, with no connection opened.

    Example:
        service = await create_and_initialize_service(
            "postgresql://user:pass@localhost/db",
            ai_provider="anthropic",
            api_key="your-api-key",
            model="claude-sonnet-5"
        )
        result = await service.generate_sql("Show all users")
    """
    database_type = database_type or RepositoryFactory.detect_database_type(database_url)
    # What create_query_service() built in 0.2.3 before the service reached the database,
    # in its order: the repository (its URL read, not connected), the AI provider and the
    # embedding provider. None of them calls anything, and a configuration error fails here,
    # as it did then, with no connection opened.
    repository = RepositoryFactory.create(database_url, schema_name, database_type)
    provider, resolved_config = _resolve_ai_provider(ai_provider, api_key, model, provider_config)
    embedding_provider = _service_embedding_provider(embedding_provider, embedding_provider_type, resolved_config)
    # Then the repository is initialized and the tables of its schema are read: a schema
    # that does not exist, or has no tables, fails here, before the service writes its
    # schema index and before any provider is called
    tables, refreshed = await _initialize_repository(repository, database_url, schema_name, database_type)
    service = _build_query_service(
        repository,
        ai_provider,
        api_key,
        model,
        schema_filters,
        embedding_provider,
        embedding_provider_type,
        schema_name,
        example_store,
        execution_port,
        error_classifier,
        repair_policy,
        semantic_resolver,
        semantic_validator,
        database_type=database_type,
        provider_config=provider_config,
        llm_validation=llm_validation,
        resolved=(provider, resolved_config, embedding_provider),
    )
    _require_tables(service, tables)
    if refreshed:
        # The tables were refreshed above, where initialize() would refresh them: it reads
        # them from the repository's cache instead, as 0.2.3 read them once
        service.schema_manager._record_refresh_before_initialize()
    # Initialized once, as in 0.2.3: the service's initialize() does not run it again
    service._repository_initialized = True
    await service.initialize(database_type)
    return service


async def _initialize_repository(
    repository: SchemaRepositoryPort, database_url: str, schema_name: str, database_type: DatabaseType
) -> tuple[list["TableInfo"], bool]:
    """Initialize the repository of a new service and read the tables of its schema (see _read_tables()).

    The tables are refreshed first when the service's SchemaManager.initialize() would
    refresh them; the second value says whether they were.
    """
    refresh = tables_refresh_due(getattr(repository, "database_url", database_url), schema_name)
    tables = await _read_tables(repository, schema_name, database_type, refresh=refresh)
    return tables, refresh


async def _check_schema(
    database_url: str,
    schema_name: str,
    database_type: DatabaseType | None,
    check_configuration: "Callable[[], object]" = lambda: None,
) -> None:
    """Raise for a schema with nothing to ask about, before few-shot examples are embedded.

    connect(examples=[...]) and the CLI's --examples embed the examples, maybe with a paid
    provider, and index them on disk before the service is built. With the built-in
    PostgreSQL and MySQL adapters the schema's tables are read first, on a short-lived
    repository: they hold no pool, and the tables stay in their disk cache, where the
    service's own repository finds them. Any other registered repository, a subclass of
    those included, is not built here: it may need its initialize(), say to open a pool,
    before it can connect, and that runs once. The service builds and initializes it, as
    in 0.2.3, and create_and_initialize_service() reads its tables before the AI provider
    is called.
    Redshift's repository, which does not check that the schema exists, is not built here
    either: its examples are embedded first, as in 0.2.3.

    ``check_configuration`` builds the caller's AI provider. It runs before the database is
    reached and after the repository is built, in create_and_initialize_service()'s order:
    a database URL that cannot be read, or a database type with no repository, fails first,
    as in 0.2.3.
    """
    from .adapters.mysql_repository import MySQLRepository

    database_type = database_type or RepositoryFactory.detect_database_type(database_url)
    repository_class = RepositoryFactory._registered_class(database_type)
    if repository_class not in (PostgreSQLRepository, MySQLRepository):
        if repository_class is None:
            # No repository for this database type: raises the NotImplementedError of 0.2.3
            RepositoryFactory.create(database_url, schema_name, database_type)
        check_configuration()
        return
    repository = RepositoryFactory.create(database_url, schema_name, database_type)
    check_configuration()
    refresh = tables_refresh_due(database_url, schema_name)
    await _read_tables(repository, schema_name, database_type, refresh=refresh)
    if refresh:
        # Recorded where the service's SchemaManager looks for it: it reads the tables from
        # the disk cache instead of refreshing them again
        record_tables_refresh(database_url, schema_name)


async def _read_tables(
    repository: SchemaRepositoryPort, schema_name: str, database_type: DatabaseType, *, refresh: bool
) -> list["TableInfo"]:
    """Run the repository's initialize(), when it has one, and return its schema's tables.

    The tables are read with get_tables(), the port method SchemaManager reads them with,
    after refresh_schema() when ``refresh`` is true, as SchemaManager.initialize() refreshes
    them: nothing else is asked of a registered repository. The built-in adapters keep the
    table list in their disk cache, where SchemaManager reads it again without connecting.

    PostgreSQLRepository.get_tables() raises SchemaNotFoundException for a schema that does
    not exist, and MySQLRepository.initialize() for a database that does not exist: it is
    raised as it is. A schema with no tables raises SchemaException. Any other failure is
    raised as 0.2.3 raised it from QueryGenerationService.initialize(): a
    QueryGenerationException ("Service initialization failed: ...") whose cause is the
    SchemaException of initialize(), such as "Database initialization failed: ...", or of
    reading the tables ("Schema initialization failed: ...").
    """
    try:
        if hasattr(repository, "initialize"):
            await repository.initialize()
    except SchemaNotFoundException:
        raise
    except Exception as error:
        raise _initialization_failed(error) from error

    try:
        if refresh:
            await repository.refresh_schema()
        tables = await repository.get_tables()
    except SchemaNotFoundException:
        raise
    except Exception as error:
        # SchemaManager.initialize() read the tables in 0.2.3, and wrapped its errors so
        schema_error = SchemaException(f"Schema initialization failed: {error!s}")
        schema_error.__cause__ = error
        raise _initialization_failed(schema_error) from schema_error

    if not tables:
        # MySQL's "public" stands for the database of the URL
        schema = getattr(repository, "schema_name", schema_name)
        if database_type is DatabaseType.REDSHIFT:
            # Redshift does not check that the schema exists: a datashare schema need not be in pg_namespace
            message = f"Schema '{schema}' has no tables that this user can see, or does not exist"
        else:
            message = f"Schema '{schema}' has no tables"
        raise SchemaException(f"{message}: there is nothing to ask about", {"schema": schema, "tables": 0})
    return tables


def _initialization_failed(error: Exception) -> QueryGenerationException:
    get_logger(__name__).error("Failed to initialize query service", error=str(error))
    return QueryGenerationException(f"Service initialization failed: {error!s}")


def _require_tables(service: QueryGenerationService, tables: list["TableInfo"]) -> None:
    """Raise SchemaException when the schema filters leave none of ``tables`` to ask about.

    ``tables`` are the schema's tables, read before the service was built (a schema with
    none was refused then). The service's SchemaManager filters them as it will filter the
    ones it reads: checked before it indexes anything, with no other read.
    """
    from .schema.filters import SYSTEM_TABLE_PREFIXES, filter_tables

    manager = service.schema_manager
    try:
        kept = manager._apply_schema_filters(tables)
    except Exception as error:
        # SchemaManager.initialize() applied the filters in 0.2.3, and wrapped its errors so
        schema_error = SchemaException(f"Schema initialization failed: {error!s}")
        schema_error.__cause__ = error
        raise _initialization_failed(schema_error) from schema_error
    if kept:
        return

    # MySQL's "public" stands for the database of the URL
    schema = getattr(service.schema_repository, "schema_name", service.schema_name)
    found = len(tables)
    message = f"No table of schema '{schema}' is left after the schema filters ({found} before filtering)"
    hint = ""
    # SchemaManager excludes tables named like system tables unless exclude_system_tables is
    # false: said when that exclusion is what leaves none, so that keeping them would keep a table
    if manager.exclude_system_tables and filter_tables(
        tables,
        include_schemas=manager.included_schemas,
        exclude_schemas=manager.excluded_schemas,
        include_tables=manager.included_tables,
        exclude_tables=manager.excluded_tables,
    ):
        prefixes = f"{', '.join(SYSTEM_TABLE_PREFIXES[:-1])} or {SYSTEM_TABLE_PREFIXES[-1]}"
        if not manager.schema_filters:
            # No filter of the user's: the default one excluded them all
            message = f"No table of schema '{schema}' is left after system tables are excluded ({found} before)"
            excluded = "by default"
            keep = (
                'schema_filters={"exclude_system_tables": False} keeps them '
                "(CLI: --schema-filters '{\"exclude_system_tables\": false}')"
            )
        elif "exclude_system_tables" in manager.schema_filters:
            # Set by the user, to a value that keeps the exclusion on
            excluded = "by exclude_system_tables"
            keep = 'setting "exclude_system_tables" to False in schema_filters keeps them (false in --schema-filters)'
        else:
            # The user's filters stay: the key is added to them, not put in their place
            excluded = "by default"
            keep = (
                'adding "exclude_system_tables": False to schema_filters keeps them '
                '(CLI: add "exclude_system_tables": false to the JSON of --schema-filters)'
            )
        hint = f". Tables whose names start with {prefixes} are excluded {excluded}; {keep}"
    raise SchemaException(f"{message}: there is nothing to ask about{hint}", {"schema": schema, "tables": found})


async def generate_sql_from_db(
    database_url: str,
    question: str,
    ai_provider: str | AIProviderPort = "openai",
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    database_type: DatabaseType | None = None,
    schema_filters: dict[str, Any] | None = None,
    embedding_provider: EmbeddingProviderPort | None = None,
    embedding_provider_type: Optional[str] = None,
    schema_name: str = "public",
    example_store: ExampleRepositoryPort | None = None,
    execution_port: QueryExecutionPort | None = None,
    error_classifier: ErrorClassifierPort | None = None,
    repair_policy: RepairPolicyPort | None = None,
    semantic_resolver: SemanticResolverPort | None = None,
    semantic_validator: SemanticValidatorPort | None = None,
    *,
    provider_config: Optional[ProviderConfig] = None,
    **kwargs,
) -> Dict[str, Any]:
    """
    One-line SQL generation with automatic schema loading.

    This is the simplest way to generate SQL from natural language. It handles
    all the setup, schema loading, and query generation in a single call.

    Args:
        database_url: Database connection URL
        question: Natural language question
        ai_provider: AI provider to use: a name (default: 'openai') or a ready provider
        api_key: API key for the AI provider
        model: Optional model name for the AI provider (e.g., 'gpt-5.6-luna').
            If None, uses the provider's default model.
        database_type: Type of database. If None, detected from the URL scheme.
        schema_filters: Optional filters to limit schema scope
        embedding_provider: Optional embedding provider instance for schema search.
        embedding_provider_type: Optional embedding provider type ('local', 'openai') to auto-create.
            If None (default), no embedding provider is used (embeddings are optional).
        schema_name: Database schema name (default: 'public')
        example_store: Optional pre-loaded few-shot examples for better SQL generation
        provider_config: Optional ProviderConfig for full control over provider settings
        **kwargs: Additional arguments passed to generate_sql(), such as execution_mode and
            max_rows (most rows kept when the SQL is executed; default NLP2SQL_MAX_ROWS,
            else 1000; None for every row)

    Returns:
        Dictionary with 'sql', 'confidence', 'explanation', etc.

    Example:
        result = await generate_sql_from_db(
            "postgresql://localhost/mydb",
            "Show me all active users",
            ai_provider="openai",
            api_key="your-api-key",
            model="gpt-5.6-luna"
        )
    """
    database_type = database_type or RepositoryFactory.detect_database_type(database_url)
    service = await create_and_initialize_service(
        database_url,
        ai_provider,
        api_key,
        model,
        database_type,
        schema_filters,
        embedding_provider,
        embedding_provider_type,
        schema_name,
        example_store,
        execution_port,
        error_classifier,
        repair_policy,
        semantic_resolver,
        semantic_validator,
        provider_config=provider_config,
    )
    return await service.generate_sql(question=question, database_type=database_type, **kwargs)
