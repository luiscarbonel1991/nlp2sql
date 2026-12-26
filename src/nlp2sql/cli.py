"""Enhanced command line interface for nlp2sql."""

import asyncio
import csv
import json
import logging
import os
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Optional, SupportsFloat, TextIO
from urllib.parse import quote

import click

from . import _NO_EMBEDDINGS, create_ai_provider, create_and_initialize_service, create_embedding_provider
from .config.settings import Settings, settings
from .core.entities import DatabaseType
from .core.runtime import ExecutionMode
from .core.provider_config import ProviderConfig
from .core.row_limit import DEFAULT_MAX_ROWS, parse_max_rows
from .core.sql_safety import has_limit_word
from .exceptions import (
    NLP2SQLException,
    ProviderAuthenticationError,
    ProviderException,
    ProviderRateLimitError,
    ProviderRequestError,
    ProviderUnavailableError,
)
from .ports.ai_provider import QueryContext
from .ports.schema_repository import TableInfo
from .schema.filters import filter_tables
from .services.query_service import GenerationParameters
from .utils.artifact_loader import (
    create_example_store_from_payload,
    load_examples_payload,
    load_semantic_context,
)
from .utils.cache_files import read_json
from .utils.redaction import mask_database_url
from .utils.storage import (
    EMBEDDINGS_LOCATION,
    EXAMPLES_LOCATION,
    existing_data_directories,
    index_directory_name,
    tables_cache_directory_name,
)


class _StderrHandler(logging.StreamHandler):
    """Writes to the current ``sys.stderr`` (click's test runner swaps it per invocation)."""

    @property
    def stream(self):  # type: ignore[override]
        return sys.stderr

    @stream.setter
    def stream(self, _value) -> None:
        pass


_cli_log_handler: Optional[logging.Handler] = None


def setup_logging(verbose: bool = False) -> None:
    """Send nlp2sql logs to stderr, so command output on stdout stays parseable.

    Level: DEBUG with --verbose, else NLP2SQL_LOG_LEVEL when set, else WARNING. Before,
    the CLI logged at INFO to stdout, mixed with the SQL and JSON it prints.
    """
    global _cli_log_handler
    if verbose:
        level = "DEBUG"
    elif "log_level" in settings.model_fields_set:
        level = settings.log_level.value
    else:
        level = "WARNING"

    library_logger = logging.getLogger("nlp2sql")
    if _cli_log_handler is not None:
        library_logger.removeHandler(_cli_log_handler)
    _cli_log_handler = _StderrHandler()
    _cli_log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    library_logger.addHandler(_cli_log_handler)
    library_logger.setLevel(level)


PROVIDER_NAMES = {"openai": "OpenAI", "anthropic": "Anthropic", "gemini": "Gemini"}


def provider_api_key(provider: str) -> Optional[str]:
    """API key from the provider's environment variable (ProviderConfig.API_KEY_ENV_VARS)."""
    env_var = ProviderConfig.API_KEY_ENV_VARS.get(provider)
    return os.getenv(env_var) if env_var else None


def configured_providers() -> list[str]:
    return [provider for provider in PROVIDER_NAMES if provider_api_key(provider)]


# What a command prints for the server given with --base-url, and its key in benchmark results
ENDPOINT_NAME = "OpenAI-compatible endpoint"
ENDPOINT_KEY = "openai-compatible"
BASE_URL_HELP = "Use another server that speaks the OpenAI API, such as Ollama or vLLM (with --provider openai)"

# The provider defaults, from the map the adapters read, so the help cannot name stale models
DEFAULT_MODELS_HELP = ", ".join(f"{model} for {provider}" for provider, model in ProviderConfig.DEFAULT_MODELS.items())


def resolve_api_key(provider: str, api_key: str | None, base_url: str | None) -> str | None:
    """The key a command sends: ``--api-key``, else the provider's environment variable.

    With ``--base-url`` only ``--api-key`` counts. The OpenAI key of the environment is for
    OpenAI, not for another server, and servers such as Ollama take no key.
    """
    if api_key or base_url:
        return api_key
    return provider_api_key(provider)


def embedding_api_key(config: ProviderConfig) -> str | None:
    """The chat key, when OpenAI embeddings may reuse it: only a key for OpenAI itself."""
    return config.api_key if config.targets_openai else None


def benchmark_embedding_provider_type(embedding_provider: str) -> str:
    """The embedding provider type `benchmark` uses for ``--embedding-provider``.

    ``auto`` is ``local`` when sentence-transformers is installed, else ``none``: tables are
    then matched by text, and few-shot examples are ignored with a warning instead of being
    sent to OpenAI's embeddings API. The other values are used as they are.
    """
    if embedding_provider != "auto":
        return embedding_provider
    try:
        # Imports sentence-transformers; the model is loaded on first use
        create_embedding_provider(provider="local")
    except ImportError:
        return _NO_EMBEDDINGS
    return "local"


def check_endpoint_options(provider: str | None, base_url: str | None, *with_base_url: str | None) -> None:
    """Reject --base-url with another provider, and options that only mean something with it."""
    if base_url and provider not in (None, "openai"):
        raise click.UsageError("--base-url is only for --provider openai")
    if not base_url and any(with_base_url):
        raise click.UsageError("--model and --api-key are used with --base-url")


# One table and one question keep a provider check to a few hundred tokens
_CHECK_SCHEMA = "Table: users\nColumns: id (integer, primary key), name (text)"
_CHECK_QUESTION = "How many users are there?"


async def check_provider(
    provider: str, api_key: str | None, *, model: str | None = None, base_url: str | None = None
) -> str:
    """Generate SQL for one small question; return "model, latency, tokens". Raises on failure."""
    config = ProviderConfig(provider=provider, api_key=api_key, model=model, base_url=base_url)
    ai_provider = create_ai_provider(config)
    started = time.perf_counter()
    response = await ai_provider.generate_query(
        QueryContext(question=_CHECK_QUESTION, database_type="postgres", schema_context=_CHECK_SCHEMA, examples=[])
    )
    elapsed = time.perf_counter() - started
    return f"{config.resolved_model}, {elapsed:.1f}s, {response.tokens_used} tokens"


def describe_provider_failure(provider: str, error: Exception, *, key_source: str | None = None) -> str:
    """What to do about a failed provider check, from the error type.

    ``key_source`` is where the key came from, when it is not the provider's environment variable.
    """
    key_source = key_source or ProviderConfig.API_KEY_ENV_VARS[provider]
    status = (getattr(error, "details", None) or {}).get("status_code")
    if isinstance(error, ImportError):
        return f"SDK not installed. Install with: pip install nlp2sql[{provider}]"
    if isinstance(error, ProviderAuthenticationError):
        return f"API key rejected ({status}). Check {key_source}"
    if isinstance(error, ProviderRateLimitError):
        return "rate limited or out of quota (429)"
    if isinstance(error, ProviderUnavailableError):
        return "provider unreachable or unavailable"
    if isinstance(error, ProviderRequestError):
        hint = ". Check the model id" if status == 404 else ""
        return f"request rejected ({status}){hint}"
    return str(error)


async def run_check(
    name: str, provider: str, api_key: str | None, *, model: str | None = None, base_url: str | None = None
) -> bool:
    """Check one provider, or one endpoint, with one real request and print one line about it."""
    endpoint = {"model": model, "base_url": base_url} if base_url else {}
    try:
        summary = await check_provider(provider, api_key, **endpoint)
    except Exception as e:
        reason = describe_provider_failure(provider, e, key_source="--api-key" if base_url else None)
        click.echo(f"   [ERROR] {name}: {reason}")
        detail = str(e).splitlines()[0] if str(e) else ""
        if detail and detail != reason:
            click.echo(f"      {detail[:200]}")
        return False
    click.echo(f"   [OK] {name}: {summary}")
    return True


async def run_provider_checks(providers: list[str]) -> list[bool]:
    """Check each provider with one real request and print one line per provider."""
    return [await run_check(PROVIDER_NAMES[provider], provider, provider_api_key(provider)) for provider in providers]


def benchmark_targets(
    providers: str | None, base_url: str | None, model: str | None, api_key: str | None
) -> dict[str, dict[str, Any]]:
    """What a benchmark measures: a results key for each target, and its ProviderConfig arguments.

    The listed providers, else every provider with an API key set. ``--base-url`` adds that
    endpoint. Given alone, the endpoint is the only target, so no hosted provider is called
    without being asked for.
    """
    if providers:
        names = [name.strip() for name in providers.split(",") if name.strip()]
    else:
        names = [] if base_url else configured_providers()
    targets: dict[str, dict[str, Any]] = {name: {"provider": name, "api_key": provider_api_key(name)} for name in names}
    if base_url:
        targets[ENDPOINT_KEY] = {"provider": "openai", "api_key": api_key, "model": model, "base_url": base_url}
    return targets


# What `benchmark -v` prints for each outcome of an answer
_OUTCOME_LINES = {"valid": ("[OK]", "valid"), "not_valid": ("[WARNING]", "not valid"), "failed": ("[ERROR]", "failed")}


def _benchmark_confidence(value: object) -> float:
    """The confidence the model wrote, as a float: 0 when it is missing or does not convert ("high")."""
    if isinstance(value, (str, SupportsFloat)):
        try:
            return float(value)
        except (TypeError, ValueError, OverflowError):
            pass
    return 0.0


@dataclass
class _BenchmarkTarget:
    """What the answers of one benchmark target came to, counted by outcome.

    Valid: ``validation["is_valid"]`` is true, the answer passed the checks; the SQL is not
    executed. Not valid: the answer came back with errors. Failed: the call raised.
    """

    valid: int = 0
    not_valid: int = 0
    failed: int = 0
    # Every call, failed or not. total_time keeps its meaning in --output-file: the answers that came back
    total_time_all_calls: float = 0
    total_time: float = 0
    total_tokens: int = 0
    confidences: list[float] = field(default_factory=list)
    first_not_valid_error: str | None = None

    @property
    def calls(self) -> int:
        return self.valid + self.not_valid + self.failed

    @property
    def avg_time(self) -> float:
        """Over every call, failed or not."""
        return self.total_time_all_calls / self.calls if self.calls else 0

    @property
    def avg_confidence(self) -> float:
        """The confidence the model wrote in the answers that came back, never used to rank."""
        return sum(self.confidences) / len(self.confidences) if self.confidences else 0

    def record(self, elapsed: float, result: dict[str, Any], failure: Exception | None) -> tuple[str, str | None]:
        """Count one call; return its outcome and its first error."""
        self.total_time_all_calls += elapsed
        if failure is not None:
            self.failed += 1
            return "failed", str(failure) or type(failure).__name__
        # An answer that came back, valid or not: what successful_queries counts
        self.total_time += elapsed
        self.total_tokens += result.get("tokens_used") or 0
        self.confidences.append(_benchmark_confidence(result.get("confidence")))
        validation = result.get("validation") or {}
        if validation.get("is_valid"):
            self.valid += 1
            return "valid", None
        self.not_valid += 1
        errors = validation.get("errors") or []
        error = str(errors[0]) if errors else None
        self.first_not_valid_error = self.first_not_valid_error or error
        return "not_valid", error

    def completed_line(self, label: str) -> str:
        if self.valid:
            return f"   [OK] {label} completed"
        if self.calls and self.failed == self.calls:
            return f"   [ERROR] {label}: every call failed"
        return f"   [WARNING] {label} completed with no valid answer"

    def result_lines(self) -> list[str]:
        rate = f" ({self.valid / self.calls * 100:.1f}%)" if self.calls else ""
        first_error = f" - first error: {self.first_not_valid_error}" if self.first_not_valid_error else ""
        return [
            f"   Valid: {self.valid} of {self.calls}{rate}",
            f"   Not valid: {self.not_valid}{first_error}",
            f"   Failed: {self.failed}",
            f"   ⏱️  Avg response time: {self.avg_time:.2f}s (all {self.calls} calls)",
            f"   🎯 Avg confidence: {self.avg_confidence:.2f}",
            f"   [PERF] Total tokens: {self.total_tokens:,}",
        ]

    def to_json(self) -> dict[str, Any]:
        """The target's entry in --output-file: the keys of 0.2.4 with their meaning, then the outcomes."""
        return {
            "total_time": self.total_time,
            "total_tokens": self.total_tokens,
            "successful_queries": self.valid + self.not_valid,
            "failed_queries": self.failed,
            "avg_confidence": self.avg_confidence,
            "confidences": self.confidences,
            "outcomes": {"valid": self.valid, "not_valid": self.not_valid, "failed": self.failed},
            "total_time_all_calls": self.total_time_all_calls,
        }


async def _measure_benchmark_target(
    generate_sql: Callable[..., Awaitable[dict[str, Any]]], questions: list[str], iterations: int, *, verbose: bool
) -> _BenchmarkTarget:
    """Ask each question ``iterations`` times; time every call and count its outcome."""
    target = _BenchmarkTarget()
    for question in questions:
        for _ in range(iterations):
            result: dict[str, Any] = {}
            failure: Exception | None = None
            started = time.perf_counter()
            try:
                result = await generate_sql(question=question)
            except Exception as e:
                failure = e
            elapsed = time.perf_counter() - started
            outcome, error = target.record(elapsed, result, failure)
            if verbose:
                marker, outcome_text = _OUTCOME_LINES[outcome]
                detail = f" - {error}" if error else ""
                click.echo(f"   {marker} '{question}' - {outcome_text} - {elapsed:.2f}s{detail}")
    return target


def _best_benchmark_target(measured: dict[str, _BenchmarkTarget]) -> str | None:
    """The target with the most valid answers, then the lowest average time.

    None unless two or more targets were measured and one gave a valid answer.
    """
    if len(measured) <= 1 or not any(target.valid for target in measured.values()):
        return None
    return max(measured, key=lambda name: (measured[name].valid, -measured[name].avg_time))


def detect_database_type(database_url: str) -> DatabaseType:
    """Detect database type from connection URL.

    This function delegates to RepositoryFactory.detect_database_type()
    for centralized database type detection logic.

    Args:
        database_url: Database connection URL

    Returns:
        Detected DatabaseType
    """
    from .factories import RepositoryFactory

    return RepositoryFactory.detect_database_type(database_url)


def validate_database_url(ctx, param, value):
    """Validate database URL format."""
    from .factories import RepositoryFactory

    # Never echo the value: a malformed URL can still contain the password
    reason = RepositoryFactory.unsupported_url_reason(value) if value else None
    if reason:
        click.echo(f"[ERROR] Invalid database URL format: {reason}", err=True)
        click.echo("Hint: Expected format: postgresql://user:pass@host:port/database", err=True)
        click.echo("Note: Examples:", err=True)
        click.echo("   postgresql://testuser:testpass@localhost:5432/testdb", err=True)
        click.echo("   postgres://demo:demo123@localhost:5433/enterprise", err=True)
        click.echo("   redshift://user:pass@cluster.region.redshift.amazonaws.com:5439/database", err=True)
        click.echo("   mysql://user:pass@localhost:3306/database (also mariadb://)", err=True)
        ctx.exit(1)
    return value


def parse_schema_filters(schema_filters: str | None) -> dict | None:
    """Parse schema filters JSON passed via CLI."""
    if not schema_filters:
        return None
    try:
        return json.loads(schema_filters)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in schema-filters: {exc.msg}.") from exc


def split_names(value: Optional[str]) -> Optional[list[str]]:
    """Parse a comma-separated option into names; None when it names nothing."""
    names = [name.strip() for name in (value or "").split(",") if name.strip()]
    return names or None


_SORT_KEYS = {
    "rows": lambda table: table.row_count or 0,
    "size": lambda table: table.size_bytes or 0,
    "columns": lambda table: len(table.columns),
}


def select_tables(  # noqa: PLR0913 — one keyword per inspect option
    tables: list[TableInfo],
    *,
    include_tables: Optional[list[str]] = None,
    exclude_tables: Optional[list[str]] = None,
    exclude_system: bool = False,
    min_rows: Optional[int] = None,
    sort_by: str = "name",
    max_tables: Optional[int] = None,
) -> list[TableInfo]:
    """Apply the inspect options: filter, keep tables with at least ``min_rows``, sort, then limit."""
    selected = filter_tables(
        tables,
        include_tables=include_tables,
        exclude_tables=exclude_tables,
        exclude_system_tables=exclude_system,
    )
    if min_rows is not None:
        selected = [table for table in selected if (table.row_count or 0) >= min_rows]
    selected.sort(key=lambda table: table.name)
    if sort_by in _SORT_KEYS:
        # Stable sort: ties stay in name order
        selected.sort(key=_SORT_KEYS[sort_by], reverse=True)
    return selected[:max_tables] if max_tables is not None else selected


def warn_about_tables(tables: list[TableInfo], schema: str, database_type: DatabaseType, min_rows: int | None) -> None:
    """Warn on stderr when inspect's answer may not be the one the user expects."""
    if not tables:
        # A valid answer here; query refuses such a schema. get_tables() raised for a
        # schema that does not exist, except on Redshift, which does not check it
        maybe_missing = ", or does not exist" if database_type == DatabaseType.REDSHIFT else ""
        click.echo(f"[WARNING] Schema '{schema}' has no tables{maybe_missing}", err=True)
    if min_rows and database_type == DatabaseType.REDSHIFT:
        click.echo("[WARNING] Redshift tables report 0 rows, so --min-rows leaves no tables", err=True)


def table_as_dict(table: TableInfo) -> dict:
    return {
        "name": table.name,
        "schema": table.schema,
        "columns": table.columns,
        "primary_keys": table.primary_keys,
        "foreign_keys": table.foreign_keys,
        "indexes": table.indexes,
        "row_count": table.row_count,
        "size_bytes": table.size_bytes,
        "description": table.description,
    }


def write_tables_csv(tables: list[TableInfo], output: TextIO) -> None:
    """One row per table; columns and foreign_keys are counts."""
    writer = csv.writer(output)
    writer.writerow(["name", "schema", "row_count", "size_bytes", "columns", "foreign_keys", "description"])
    for table in tables:
        writer.writerow(
            [
                table.name,
                table.schema,
                table.row_count if table.row_count is not None else "",
                table.size_bytes if table.size_bytes is not None else "",
                len(table.columns),
                len(table.foreign_keys),
                table.description or "",
            ]
        )


_SIZE_STEP = 1024


def _format_size(size_bytes: Optional[int]) -> str:
    if size_bytes is None:
        return "-"
    if size_bytes < _SIZE_STEP:
        return f"{size_bytes} B"
    size = size_bytes / _SIZE_STEP
    for unit in ("KB", "MB", "GB"):
        if size < _SIZE_STEP:
            return f"{size:.1f} {unit}"
        size /= _SIZE_STEP
    return f"{size:.1f} TB"


def render_tables(tables: list[TableInfo]) -> str:
    """Plain-text table: name left-aligned, numbers right-aligned."""
    headers = ["Table", "Rows", "Size", "Columns", "Foreign keys"]
    rows = [
        [
            table.name,
            f"{table.row_count:,}" if table.row_count is not None else "-",
            _format_size(table.size_bytes),
            str(len(table.columns)),
            str(len(table.foreign_keys)),
        ]
        for table in tables
    ]
    widths = [max(len(cell) for cell in column) for column in zip(headers, *rows)]

    def line(cells: list[str]) -> str:
        first = cells[0].ljust(widths[0])
        rest = [cell.rjust(width) for cell, width in zip(cells[1:], widths[1:])]
        return "  ".join([first, *rest]).rstrip()

    return "\n".join([line(headers), "  ".join("-" * width for width in widths), *map(line, rows)])


def write_tables(tables: list[TableInfo], output_format: str, output: TextIO) -> None:
    """Write the selected tables as json, csv or a plain-text table."""
    if output_format == "json":
        json.dump([table_as_dict(table) for table in tables], output, indent=2)
    elif output_format == "csv":
        write_tables_csv(tables, output)
    else:
        click.echo(render_tables(tables), file=output)


def write_schema_summary(tables: list[TableInfo], total: int, database_url: str, schema: str, output: TextIO) -> None:
    shown = f"{len(tables)}" if len(tables) == total else f"{len(tables)} (of {total})"
    click.echo("[STATS] Database Schema Summary", file=output)
    click.echo("=" * 30, file=output)
    click.echo(f"Database URL: {mask_database_url(database_url)}", file=output)
    click.echo(f"Schema: {schema}", file=output)
    click.echo(f"Total tables: {shown}", file=output)
    click.echo(f"Total columns: {sum(len(table.columns) for table in tables):,}", file=output)
    click.echo(f"Tables with foreign keys: {sum(1 for table in tables if table.foreign_keys)}", file=output)


def resolve_execution_mode(validate: bool, repair: bool) -> str:
    """Resolve CLI validate/repair flags into the public execution mode."""
    if repair:
        return ExecutionMode.GENERATE_VALIDATE_REPAIR.value
    if validate:
        return ExecutionMode.GENERATE_AND_VALIDATE.value
    return ExecutionMode.GENERATE_ONLY.value


def echo_not_executed(result: dict, *, run_requested: bool) -> None:
    """The line ``query`` prints when the SQL of ``result`` was not executed.

    It comes last after the verdict, after the change-request warning if there is one.
    Read from the result, not from the flags: ``metadata["execution_validation"]`` is missing,
    not enabled, or has ``success`` None. With ``--validate`` an answer can still stop before
    execution. SQL that was sent to execution and failed or was refused gets no line: its own
    error, ``Execution failed: ...``, is among the validation errors. The hint to pass
    ``--validate`` is left out when it was given (or ``--repair``), and for an answer with no
    SQL (``validation["no_query_reason"]``), which has nothing to run.
    """
    execution = (result.get("metadata") or {}).get("execution_validation") or {}
    if execution.get("enabled") and execution.get("success") is not None:
        return
    no_query = (result.get("validation") or {}).get("no_query_reason") is not None
    hint = "" if run_requested or no_query else " (use --validate to run it)"
    click.echo(f"[INFO] SQL not executed{hint}")


class MaxRowsType(click.ParamType):
    """``--max-rows``: a whole number of 1 or more, or ``all`` (any case), kept as ``"all"``.

    ``all`` is not turned into None here: None is the option left out, which leaves the cap
    to NLP2SQL_MAX_ROWS.
    """

    name = "integer|all"

    def convert(self, value: object, param: click.Parameter | None, ctx: click.Context | None) -> int | str:
        try:
            rows = parse_max_rows(str(value), source="--max-rows")
        except ValueError as error:
            self.fail(str(error), param, ctx)
        return "all" if rows is None else rows


def _added_limit(sql: str, executed_sql: str) -> int | None:
    """The n of `` LIMIT n`` when ``executed_sql`` is ``sql`` with that LIMIT appended.

    apply_row_limit() appends it after the code, without a trailing semicolon or comment.
    """
    code, separator, count = executed_sql.rpartition(" LIMIT ")
    if separator and code and count.isascii() and count.isdigit() and sql.startswith(code):
        return int(count)
    return None


def _rows(count: int) -> str:
    """``1 row``, ``1,000 rows``."""
    return f"{count:,} row" if count == 1 else f"{count:,} rows"


def echo_executed_sql(sql: str, executed_sql: str | None) -> None:
    """The line with the SQL that ran, when it is not the SQL printed above it."""
    if not executed_sql or executed_sql == sql:
        return
    added = _added_limit(sql, executed_sql)
    how = f" (LIMIT {added} added by nlp2sql to read at most {_rows(added - 1)})" if added else ""
    click.echo(f"[INFO] Executed SQL{how}: {executed_sql}")


def describe_row_cap(option: int | str | None, row_limit: int) -> str:
    """Where the cap of ``query`` came from: --max-rows, NLP2SQL_MAX_ROWS or the default."""
    if option is not None:
        return f"--max-rows {row_limit}"
    if "max_rows" in settings.model_fields_set:
        return f"NLP2SQL_MAX_ROWS={row_limit}"
    return f"--max-rows {row_limit}, the default"


def echo_row_cap(result: dict, *, option: int | str | None, dialect: DatabaseType) -> None:
    """The lines ``query`` prints when nlp2sql changed the SQL it ran or cut its result.

    They come after the verdict, the change-request warning and the not-executed line. The
    first is the SQL that ran, when it is not ``result["sql"]``: with the LIMIT nlp2sql
    added, also when the execution failed, since the database error can quote it. The
    second, after a successful execution whose result was cut at the row cap, names the cap,
    where it came from (``option`` is what ``--max-rows`` gave: None, a number or ``"all"``)
    and why the database had more rows. ``query`` prints no rows.
    """
    execution = (result.get("metadata") or {}).get("execution_validation") or {}
    sql = result.get("sql") or ""
    if execution.get("success") is False:
        echo_executed_sql(sql, execution.get("executed_sql"))
        return
    if execution.get("success") is not True:
        return
    run = execution.get("result") or {}
    executed_sql = run.get("executed_sql") or sql
    echo_executed_sql(sql, executed_sql)
    row_limit = result.get("row_limit", run.get("row_limit"))
    if not result.get("truncated") or row_limit is None:
        return
    if executed_sql == sql:
        why = "the SQL returns more rows"
    elif has_limit_word(sql, dialect=dialect):
        why = "the SQL has no outer LIMIT"
    else:
        why = "the SQL has no LIMIT"
    count = run.get("row_count")
    count = count if isinstance(count, int) else row_limit
    click.echo(
        f"[INFO] Read {_rows(count)}: the result was cut at {describe_row_cap(option, row_limit)} ({why}). "
        "Use --max-rows all for every row."
    )


def echo_runtime_metadata(
    result: dict,
    *,
    show_semantic_context: bool,
    show_sql_intent_plan: bool,
    show_selected_examples: bool,
) -> None:
    """Print optional semantic/runtime metadata sections."""
    metadata = result.get("metadata", {})
    if show_semantic_context and metadata.get("semantic_context"):
        click.echo("\nSemantic Context:")
        click.echo(json.dumps(metadata["semantic_context"], indent=2))
    if show_sql_intent_plan and metadata.get("sql_intent_plan"):
        click.echo("\nSQL Intent Plan:")
        click.echo(json.dumps(metadata["sql_intent_plan"], indent=2))
    if show_selected_examples and metadata.get("selected_examples"):
        click.echo("\nSelected Examples:")
        click.echo(json.dumps(metadata["selected_examples"], indent=2))


def describe_parameter_source(source: str, option: str, env_var: str, settings_field: str) -> str:
    """Where ``query`` took max_tokens or temperature from: its option, the variable or the default.

    ``source`` is the one GenerationParameters reports. ``query`` gives its options to
    ProviderConfig, so a value of the provider is the option's.
    """
    if source != "settings":
        return option
    return env_var if settings_field in settings.model_fields_set else "default"


def echo_generation_parameters(parameters: GenerationParameters) -> None:
    """The --verbose lines for the temperature and the response budget of the question."""
    temperature_source = describe_parameter_source(
        parameters.temperature_source, "--temperature", "NLP2SQL_TEMPERATURE", "default_temperature"
    )
    max_tokens_source = describe_parameter_source(
        parameters.max_tokens_source, "--max-tokens", "NLP2SQL_MAX_TOKENS", "default_max_tokens"
    )
    click.echo(f"🌡️  Temperature: {parameters.temperature} ({temperature_source})")
    click.echo(f"📏 Max tokens: {parameters.max_tokens} ({max_tokens_source})")


# `--config` and `init` never did anything: no command reads a configuration file. They are
# hidden from --help and warn on stderr until 0.3.0 removes them (#129, #140). click's own
# `deprecated` argument on an option needs click 8.2, and nlp2sql allows click 8.0.
_CONFIGURATION_INSTEAD = "Use environment variables and command options (docs/CONFIGURATION.md)."
_CONFIG_OPTION_DEPRECATION = (
    "[WARNING] --config is deprecated and has no effect: no command reads the file. "
    f"It will be removed in 0.3.0. {_CONFIGURATION_INSTEAD}"
)
_INIT_DEPRECATION = (
    "[WARNING] nlp2sql init is deprecated and has no effect: no command reads the file it writes. "
    f"It will be removed in 0.3.0. {_CONFIGURATION_INSTEAD}"
)


@click.group()
@click.version_option()
@click.option("--verbose", "-v", is_flag=True, help="Enable verbose output")
@click.option("--config", type=click.Path(), hidden=True, help="Deprecated, has no effect; removed in 0.3.0")
@click.pass_context
def cli(ctx, verbose, config):
    """nlp2sql - Advanced Natural Language to SQL converter with multiple AI providers."""
    ctx.ensure_object(dict)
    ctx.obj["verbose"] = verbose

    if config is not None:
        click.echo(_CONFIG_OPTION_DEPRECATION, err=True)

    setup_logging(verbose)

    if verbose:
        click.echo("[CONFIG] Verbose mode enabled")


@cli.command(name="version")
def version():
    """Show the version of the tool."""
    from . import __version__

    click.echo(f"nlp2sql version {__version__}")


@cli.command(name="config")
@click.pass_context
def config(ctx):
    """Show the current configuration."""
    verbose = ctx.obj.get("verbose", False)

    click.echo("[CONFIG] Current Configuration")
    click.echo("=" * 25)
    click.echo(f"Verbose mode: {'✅' if verbose else '❌'}")

    click.echo("\n🔑 API Keys Status:")
    for provider, name in PROVIDER_NAMES.items():
        env_var = ProviderConfig.API_KEY_ENV_VARS[provider]
        if provider_api_key(provider):
            click.echo(f"   [OK] {name} ({env_var}): Set")
        else:
            click.echo(f"   [ERROR] {name} ({env_var}): Not set")

    db_url = os.getenv("DATABASE_URL")
    click.echo("\n[DATABASE] Database Connection:")
    if db_url:
        click.echo(f"   [OK] DATABASE_URL: {mask_database_url(db_url)}")
    else:
        click.echo("   [ERROR] DATABASE_URL: Not set")


@cli.command(name="init", hidden=True)
def init():
    """Deprecated: write nplsql.toml, which no command reads. Removed in 0.3.0."""
    click.echo(_INIT_DEPRECATION, err=True)
    config_path = Path("nplsql.toml")
    if config_path.exists():
        click.echo("[ERROR] Configuration file already exists.")
        return

    config_content = """# nplsql configuration file

[default]
provider = "openai"
database_url = "postgresql://user:pass@host:port/db"

[providers.openai]
api_key = "$OPENAI_API_KEY"

[providers.anthropic]
api_key = "$ANTHROPIC_API_KEY"

[providers.gemini]
api_key = "$GOOGLE_API_KEY"
"""
    config_path.write_text(config_content)
    click.echo(f"[OK] Created configuration file: {config_path}")


@cli.command()
@click.option("--database-url", required=True, callback=validate_database_url, help="Database connection URL")
@click.option("--schema", default="public", help="Database schema name")
@click.option("--output", type=click.File("w"), default="-", help="Output file (default: stdout)")
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["json", "table", "summary", "csv"]),
    default="summary",
    help="Output format",
)
@click.option("--include-tables", help="Comma-separated list of tables to include")
@click.option("--exclude-tables", help="Comma-separated list of tables to exclude")
@click.option("--exclude-system", is_flag=True, help="Exclude system tables (pg_, sql_, information_schema, ...)")
@click.option(
    "--min-rows",
    type=int,
    help="Only show tables with at least N rows (PostgreSQL statistics estimate; Redshift reports 0 rows)",
)
@click.option("--max-tables", type=int, help="Limit number of tables shown")
@click.option(
    "--sort-by",
    type=click.Choice(["name", "rows", "size", "columns"]),
    default="name",
    help="Sort tables by field (rows, size and columns: largest first; rows and size are PostgreSQL estimates)",
)
@click.pass_context
def inspect(
    ctx,
    database_url: str,
    schema: str,
    output,
    output_format: str,
    include_tables: Optional[str],
    exclude_tables: Optional[str],
    exclude_system: bool,
    min_rows: Optional[int],
    max_tables: Optional[int],
    sort_by: str,
):
    """Inspect database schema with advanced filtering and analysis."""
    verbose = ctx.obj.get("verbose", False)

    async def _inspect():
        try:
            # Detect database type and create appropriate repository using factory
            from .factories import RepositoryFactory

            database_type = detect_database_type(database_url)

            if verbose:
                click.echo(f"[DATABASE] Detected database type: {database_type.value}")

            try:
                repo = await RepositoryFactory.create_and_initialize(database_url, schema, database_type)
            except NotImplementedError as e:
                click.echo(f"[ERROR] {e}", err=True)
                sys.exit(1)

            all_tables = await repo.get_tables()
            # MySQL reads the database of the URL, whatever --schema defaults to
            schema_name = getattr(repo, "schema_name", schema)
            warn_about_tables(all_tables, schema_name, database_type, min_rows)
            tables = select_tables(
                all_tables,
                include_tables=split_names(include_tables),
                exclude_tables=split_names(exclude_tables),
                exclude_system=exclude_system,
                min_rows=min_rows,
                sort_by=sort_by,
                max_tables=max_tables,
            )

            if output_format == "summary":
                write_schema_summary(tables, len(all_tables), database_url, schema_name, output)
            else:
                write_tables(tables, output_format, output)

        except NLP2SQLException as e:
            click.echo(f"[ERROR] Application Error: {e!s}", err=True)
            if verbose and hasattr(e, "details"):
                click.echo(f"   Details: {e.details}", err=True)
            sys.exit(1)

        except Exception as e:
            click.echo(f"[ERROR] An unexpected error occurred: {e!s}", err=True)
            if verbose:
                import traceback

                click.echo(traceback.format_exc(), err=True)
            sys.exit(1)

    asyncio.run(_inspect())


@cli.command()
@click.option("--database-url", required=True, callback=validate_database_url, help="Database connection URL")
@click.option("--question", required=True, help="Natural language question")
@click.option("--schema", default="public", help="Database schema name")
@click.option(
    "--provider",
    default="openai",
    type=click.Choice(["openai", "anthropic", "gemini"]),
    help="AI provider to use (default: openai)",
)
@click.option("--api-key", help="API key (or use environment variables)")
@click.option("--model", default=None, help=f"AI model name (default: {DEFAULT_MODELS_HELP})")
@click.option("--base-url", help=f"{BASE_URL_HELP}. Only --api-key is sent there, never OPENAI_API_KEY")
@click.option("--explain", is_flag=True, help="Include detailed explanation")
@click.option(
    "--temperature",
    type=float,
    default=None,
    help="Model temperature (0.0-1.0), for the models that take one "
    f"(default: NLP2SQL_TEMPERATURE, else {Settings.model_fields['default_temperature'].default})",
)
@click.option(
    "--max-tokens",
    type=int,
    default=None,
    help="Maximum tokens for response "
    f"(default: NLP2SQL_MAX_TOKENS, else {Settings.model_fields['default_max_tokens'].default})",
)
@click.option("--schema-filters", help="JSON string with schema filters")
@click.option("--semantic-context-file", type=click.Path(exists=True), help="Path to semantic context JSON/YAML")
@click.option("--semantic-context-json", help="Inline semantic context JSON")
@click.option("--examples-file", type=click.Path(exists=True), help="Path to few-shot examples JSON/YAML")
@click.option("--examples-json", help="Inline few-shot examples JSON")
@click.option("--show-semantic-context", is_flag=True, help="Print the semantic context used at runtime")
@click.option("--show-sql-intent-plan", is_flag=True, help="Print the SQL intent plan built for the question")
@click.option("--show-selected-examples", is_flag=True, help="Print metadata for selected few-shot examples")
@click.option("--validate", "run_validation", is_flag=True, help="Execute generated SQL for validation")
@click.option("--repair", is_flag=True, help="Retry with repair on execution or semantic failures")
@click.option(
    "--max-rows",
    type=MaxRowsType(),
    metavar="INTEGER|all",
    default=None,
    help="Most rows to read when the SQL is executed (--validate, --repair); 'all' reads every row. "
    f"Default: NLP2SQL_MAX_ROWS, else {DEFAULT_MAX_ROWS}",
)
@click.option(
    "--embedding-provider",
    type=click.Choice(["auto", "local", "openai", "none"]),
    default="auto",
    help="Embedding provider: 'auto' (local when sentence-transformers is installed, else none, but few-shot "
    "examples then go to OpenAI's embeddings API with OPENAI_API_KEY), 'local' (sentence-transformers: "
    "pip install 'nlp2sql[embeddings-local]'), 'openai' (OpenAI's embeddings API), or 'none' (no embeddings: "
    "tables are matched by text, and few-shot examples are ignored)",
)
@click.option(
    "--llm-validation",
    is_flag=True,
    help="Also ask the LLM to review the generated SQL (a second call; default: NLP2SQL_LLM_VALIDATION)",
)
@click.pass_context
def query(
    ctx,
    database_url: str,
    question: str,
    schema: str,
    provider: str,
    api_key: Optional[str],
    model: Optional[str],
    base_url: str | None,
    explain: bool,
    temperature: float | None,
    max_tokens: int | None,
    schema_filters: Optional[str],
    semantic_context_file: Optional[str],
    semantic_context_json: Optional[str],
    examples_file: Optional[str],
    examples_json: Optional[str],
    show_semantic_context: bool,
    show_sql_intent_plan: bool,
    show_selected_examples: bool,
    run_validation: bool,
    repair: bool,
    max_rows: int | str | None,
    embedding_provider: str,
    llm_validation: bool,
):
    """Generate SQL from natural language question with advanced options."""
    verbose = ctx.obj.get("verbose", False)
    check_endpoint_options(provider, base_url)

    async def _query():
        try:
            if verbose:
                click.echo(f"[CONFIG] Using provider: {provider}")
                if base_url:
                    click.echo(f"[CONFIG] Endpoint: {base_url}")
                click.echo(f"[CONFIG] Embedding provider: {embedding_provider}")

            filters = parse_schema_filters(schema_filters)

            # The key of --api-key, else of the environment. Another endpoint may need none
            final_api_key = resolve_api_key(provider, api_key, base_url)
            if not final_api_key and not base_url:
                env_var = ProviderConfig.API_KEY_ENV_VARS[provider]
                click.echo(f"[ERROR] No API key provided. Set {env_var} or use --api-key", err=True)
                sys.exit(1)

            # Detect database type from URL
            database_type = detect_database_type(database_url)

            if verbose:
                click.echo(f"[DATABASE] Detected database type: {database_type.value}")

            # "auto" lets the service and the example store choose; "none" is passed on, and
            # means no embeddings at all
            embedding_provider_type = None if embedding_provider == "auto" else embedding_provider

            semantic_context = load_semantic_context(
                file_path=semantic_context_file,
                inline_json=semantic_context_json,
            )
            examples_payload = load_examples_payload(
                file_path=examples_file,
                inline_json=examples_json,
                database_type=database_type,
            )
            # Build unified provider config. Without --temperature and --max-tokens the two are
            # None, and the service takes NLP2SQL_TEMPERATURE and NLP2SQL_MAX_TOKENS, as ask() does
            provider_config = ProviderConfig(
                provider=provider,
                api_key=final_api_key,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                base_url=base_url,
            )
            example_store = await create_example_store_from_payload(
                examples=examples_payload,
                database_url=database_url,
                schema_name=schema,
                embedding_provider_type=embedding_provider_type,
                api_key=embedding_api_key(provider_config),
                provider_config=provider_config,
            )

            # Create service
            service = await create_and_initialize_service(
                database_url=database_url,
                provider_config=provider_config,
                database_type=database_type,
                schema_filters=filters,
                schema_name=schema,
                embedding_provider_type=embedding_provider_type,
                example_store=example_store,
                # Without the flag, NLP2SQL_LLM_VALIDATION decides
                llm_validation=True if llm_validation else None,
            )
            if verbose:
                # The values the question is asked with, resolved where generate_sql resolves them
                echo_generation_parameters(service._generation_parameters())

            # Without --max-rows the service takes NLP2SQL_MAX_ROWS, else 1000
            row_cap = {} if max_rows is None else {"max_rows": None if max_rows == "all" else max_rows}
            # Generate SQL
            result = await service.generate_sql(
                question=question,
                database_type=database_type,
                include_explanation=explain,
                execution_mode=resolve_execution_mode(run_validation, repair),
                semantic_context=semantic_context,
                **row_cap,
            )

            # Output results
            click.echo(f"❓ Question: {question}")
            click.echo(f"AI: Provider: {provider.title()}")
            click.echo(f"Note: SQL: {result['sql']}")
            click.echo(f"[STATS] Confidence: {result['confidence']}")
            click.echo(f"[PERF] Tokens used: {result['tokens_used']}")

            if explain and "explanation" in result:
                click.echo(f"Hint: Explanation: {result['explanation']}")

            if "validation" in result:
                validation = result["validation"]
                if validation["is_valid"]:
                    click.echo("[OK] SQL validation: Passed")
                else:
                    click.echo(f"[WARNING] SQL validation issues: {validation.get('errors', [])}")
                if validation.get("change_request_warning"):
                    click.echo(f"[WARNING] {validation['change_request_warning']}")
                echo_not_executed(result, run_requested=run_validation or repair)
                echo_row_cap(result, option=max_rows, dialect=database_type)

            echo_runtime_metadata(
                result,
                show_semantic_context=show_semantic_context,
                show_sql_intent_plan=show_sql_intent_plan,
                show_selected_examples=show_selected_examples,
            )

        except ProviderException as e:
            click.echo(f"[ERROR] Provider Error: {e!s}", err=True)
            if hasattr(e, "provider"):
                click.echo(f"   Provider: {e.provider}", err=True)
            if hasattr(e, "status_code"):
                click.echo(f"   Status Code: {e.status_code}", err=True)
            if verbose and hasattr(e, "details"):
                click.echo(f"   Details: {e.details}", err=True)
            sys.exit(1)

        except NLP2SQLException as e:
            click.echo(f"[ERROR] Application Error: {e!s}", err=True)
            if verbose and hasattr(e, "details"):
                click.echo(f"   Details: {e.details}", err=True)
            sys.exit(1)

        except Exception as e:
            click.echo(f"[ERROR] An unexpected error occurred: {e!s}", err=True)
            if verbose:
                import traceback

                click.echo(traceback.format_exc(), err=True)
            sys.exit(1)

    asyncio.run(_query())


@cli.command()
@click.pass_context
def setup(ctx):
    """Interactive setup and configuration for nlp2sql."""
    click.echo("nlp2sql - Interactive Setup")
    click.echo("=" * 40)

    click.echo("\n🔑 API Keys Status:")
    available_providers = []

    for provider, name in PROVIDER_NAMES.items():
        key = provider_api_key(provider)
        if key:
            masked_key = f"{key[:8]}...{key[-4:]}" if len(key) > 12 else "***"
            click.echo(f"   [OK] {name}: {masked_key}")
            available_providers.append(provider)
        else:
            click.echo(f"   [ERROR] {name}: Not set ({ProviderConfig.API_KEY_ENV_VARS[provider]})")

    if not available_providers:
        click.echo("\n[WARNING] No API keys found!")
        click.echo("Hint: Set at least one API key:")
        click.echo("   export OPENAI_API_KEY=your-openai-key")
        click.echo("   export ANTHROPIC_API_KEY=your-anthropic-key")
        click.echo("   export GOOGLE_API_KEY=your-google-key")
        return

    click.echo(f"\n[OK] Available providers: {', '.join(available_providers)}")

    # Interactive configuration
    if click.confirm("\n[CONFIG] Would you like to test your API keys? (one small request each)"):
        click.echo("\n🧪 Testing API providers...")
        asyncio.run(run_provider_checks(available_providers))

    # Database setup
    if click.confirm("\n[DATABASE] Would you like to configure a database connection?"):
        _setup_database()

    click.echo("\n[SUCCESS] Setup completed!")
    click.echo("Hint: Run 'nlp2sql validate' to verify your configuration")


# The databases nlp2sql has adapters for, by URL scheme, with the port each one listens on
SETUP_DEFAULT_PORTS = {"postgresql": "5432", "redshift": "5439", "mysql": "3306", "mariadb": "3306"}

# Stands for the password in the URL that setup prints. Setup does not ask for the password:
# it would only print it, and the terminal keeps what is printed.
PASSWORD_PLACEHOLDER = "<password>"  # noqa: S105 (not a password)

# What a password cannot hold as typed in the export line. urllib, which reads PostgreSQL and
# MySQL URLs, ends the host at / ? or # and refuses a [ or ] that does not hold an IPv6 address;
# every adapter decodes %XX; psql and SQLAlchemy end the password at the first @; a ' ends the
# single quotes of the export line, which keep $ ` " \ and ! as typed. A : can stay: the user
# name ends at the first one, and setup encodes the user name.
PASSWORD_CHARACTERS_TO_ENCODE = "@/?#%[]'"  # noqa: S105 (not a password)


def _setup_database():
    """Interactive database setup: prints a DATABASE_URL with a placeholder for the password."""
    click.echo("\n[STATS] Database Configuration")
    click.echo("-" * 30)

    db_type = click.prompt("Select database type", type=click.Choice(list(SETUP_DEFAULT_PORTS)), default="postgresql")
    default_port = SETUP_DEFAULT_PORTS[db_type]

    host = click.prompt("Host", default="localhost")
    port = click.prompt("Port", default=default_port)
    username = click.prompt("Username")
    database = click.prompt("Database name")

    db_url = f"{db_type}://{quote(username, safe='')}:{PASSWORD_PLACEHOLDER}@{host}:{port}/{database}"
    encodings = ", ".join(f"{character} as {quote(character, safe='')}" for character in PASSWORD_CHARACTERS_TO_ENCODE)

    click.echo(f"\nNote: Connection string: {db_url}")
    click.echo(f"Hint: Save this to your environment, with your password in place of {PASSWORD_PLACEHOLDER}:")
    click.echo(f"   export DATABASE_URL='{db_url}'")
    click.echo("Hint: Percent-encode these characters in the password:")
    click.echo(f"   {encodings}")


@cli.command()
@click.pass_context
def validate(ctx):
    """Validate nlp2sql configuration and test all components."""
    verbose = ctx.obj.get("verbose", False)

    click.echo("Info: nlp2sql - Configuration Validation")
    click.echo("=" * 45)

    tests = []

    click.echo("\n🔑 Testing API Keys (one small request each)...")
    if verbose:
        for provider, name in PROVIDER_NAMES.items():
            if not provider_api_key(provider):
                click.echo(f"   [WARNING] {name}: Not configured ({ProviderConfig.API_KEY_ENV_VARS[provider]})")
    tests.extend(asyncio.run(run_provider_checks(configured_providers())))

    # Test database connection if provided
    db_url = os.getenv("DATABASE_URL")
    if db_url:
        click.echo("\n[DATABASE] Testing Database Connection...")
        try:
            asyncio.run(_test_database(db_url, verbose))
            click.echo("   [OK] Database connection: Success")
            tests.append(True)
        except Exception as e:
            click.echo(f"   [ERROR] Database connection: {e!s}")
            tests.append(False)
    elif verbose:
        click.echo("\n[WARNING] No DATABASE_URL configured")

    if not _print_validation_summary(tests):
        sys.exit(1)


def _print_validation_summary(tests: list[bool]) -> bool:
    """Print the summary; True only when something was checked and everything passed."""
    passed, total = sum(tests), len(tests)
    click.echo("\n[STATS] Validation Summary:")
    click.echo(f"   Tests passed: {passed}/{total}")
    if total == 0:
        click.echo("[ERROR] Nothing to validate: set an API key or DATABASE_URL.")
    elif passed == total:
        click.echo("[SUCCESS] All tests passed! nlp2sql is ready to use!")
    elif passed > 0:
        click.echo("[WARNING] Some tests passed. Check failures above.")
    else:
        click.echo("[ERROR] All tests failed. Please check your configuration.")
    return total > 0 and passed == total


async def _test_database(db_url: str, verbose: bool = False):
    """Test database connection."""
    from .factories import RepositoryFactory

    if verbose:
        click.echo(f"Info: Connecting to: {mask_database_url(db_url)}")

    await RepositoryFactory.create_and_initialize(db_url)
    if verbose:
        click.echo("   Connection established successfully")


@cli.group()
def providers():
    """Manage AI providers."""
    pass


@providers.command("list")
def providers_list():
    """List all available AI providers."""
    click.echo("AI: Available AI Providers")
    click.echo("=" * 30)

    contexts = {"openai": "1.05M tokens (922K input)", "anthropic": "1M tokens", "gemini": "1M tokens"}
    providers_info = [
        {
            "name": name,
            "provider": provider,
            "env_var": ProviderConfig.API_KEY_ENV_VARS[provider],
            "models": f"default: {ProviderConfig.DEFAULT_MODELS[provider]}",
            "context": contexts[provider],
        }
        for provider, name in PROVIDER_NAMES.items()
    ]

    for provider in providers_info:
        api_key = os.getenv(provider["env_var"])
        status = "[OK] Configured" if api_key else "[ERROR] Not configured"

        click.echo(f"\nAI: {provider['name']}")
        click.echo(f"   Provider: {provider['provider']}")
        click.echo(f"   Models: {provider['models']}")
        click.echo(f"   Context: {provider['context']}")
        click.echo(f"   Status: {status}")
        click.echo(f"   Setup: export {provider['env_var']}=your-key")


@providers.command("test")
@click.option(
    "--provider",
    type=click.Choice(sorted(ProviderConfig.SUPPORTED_PROVIDERS)),
    help="Test one provider (default: every provider with an API key set)",
)
@click.option("--base-url", help=f"Test that server instead. {BASE_URL_HELP}")
@click.option("--model", help="Model to ask for, with --base-url")
@click.option("--api-key", help="API key of that server, with --base-url. OPENAI_API_KEY is not sent there")
def providers_test(provider, base_url: str | None, model: str | None, api_key: str | None):
    """Check AI providers with one small SQL generation request each (exit 1 if any fails)."""
    check_endpoint_options(provider, base_url, model, api_key)
    if base_url:
        click.echo("🧪 Testing AI Providers")
        click.echo("=" * 25)
        if not asyncio.run(run_check(ENDPOINT_NAME, "openai", api_key, model=model, base_url=base_url)):
            sys.exit(1)
        return
    if provider and not provider_api_key(provider):
        click.echo(f"[ERROR] {PROVIDER_NAMES[provider]}: no API key. Set {ProviderConfig.API_KEY_ENV_VARS[provider]}")
        sys.exit(1)
    providers_to_test = [provider] if provider else configured_providers()
    if not providers_to_test:
        env_vars = ", ".join(ProviderConfig.API_KEY_ENV_VARS.values())
        click.echo(f"[ERROR] No providers configured. Set one of: {env_vars}")
        sys.exit(1)

    click.echo("🧪 Testing AI Providers")
    click.echo("=" * 25)
    results = asyncio.run(run_provider_checks(providers_to_test))
    if not all(results):
        sys.exit(1)


@cli.command()
@click.option("--database-url", required=True, callback=validate_database_url, help="Database connection URL")
@click.option("--schema", default="public", help="Database schema name")
@click.option(
    "--questions", type=click.Path(exists=True, dir_okay=False), help="File with test questions (one per line)"
)
@click.option("--providers", help="Comma-separated list of providers to test")
@click.option("--base-url", help=f"Also measure that server; alone, only that server. {BASE_URL_HELP}")
@click.option("--model", help="Model to ask for, with --base-url")
@click.option("--api-key", help="API key of that server, with --base-url. OPENAI_API_KEY is not sent there")
@click.option("--iterations", type=int, default=3, help="Number of iterations per test")
@click.option("--schema-filters", help="JSON string with schema filters")
@click.option("--semantic-context-file", type=click.Path(exists=True), help="Path to semantic context JSON/YAML")
@click.option("--semantic-context-json", help="Inline semantic context JSON")
@click.option("--examples-file", type=click.Path(exists=True), help="Path to few-shot examples JSON/YAML")
@click.option("--examples-json", help="Inline few-shot examples JSON")
@click.option(
    "--embedding-provider",
    type=click.Choice(["auto", "local", "openai", "none"]),
    default="auto",
    help="Embedding provider for schema/examples: 'auto' (local when sentence-transformers is installed, else "
    "none), 'local' (sentence-transformers: pip install 'nlp2sql[embeddings-local]'), 'openai' (OpenAI's "
    "embeddings API), or 'none' (no embeddings: tables are matched by text, and few-shot examples are ignored)",
)
@click.option("--output-file", type=click.Path(), help="Output file to save benchmark results (JSON format)")
@click.pass_context
def benchmark(
    ctx,
    database_url: str,
    schema: str,
    questions: Optional[str],
    providers: Optional[str],
    base_url: str | None,
    model: str | None,
    api_key: str | None,
    iterations: int,
    schema_filters: Optional[str],
    semantic_context_file: Optional[str],
    semantic_context_json: Optional[str],
    examples_file: Optional[str],
    examples_json: Optional[str],
    embedding_provider: str,
    output_file: Optional[str],
):
    """Benchmark different AI providers performance."""
    verbose = ctx.obj.get("verbose", False)
    check_endpoint_options(None, base_url, model, api_key)
    # The listed providers, else every provider with an API key set, and the --base-url endpoint
    test_providers = benchmark_targets(providers, base_url, model, api_key)
    if not test_providers:
        env_vars = ", ".join(ProviderConfig.API_KEY_ENV_VARS.values())
        raise click.UsageError(f"No providers configured. Give --providers or --base-url, or set one of: {env_vars}")
    labels = {name: ENDPOINT_NAME if name == ENDPOINT_KEY else name.title() for name in test_providers}

    async def _benchmark():
        filters = parse_schema_filters(schema_filters)
        database_type = detect_database_type(database_url)
        semantic_context = load_semantic_context(
            file_path=semantic_context_file,
            inline_json=semantic_context_json,
        )

        # Default test questions
        default_questions = [
            "Count total users",
            "Show active customers",
            "Find recent orders",
            "Calculate monthly revenue",
            "List top products",
        ]

        # Load questions from file (click has checked that it exists) or use defaults
        test_questions = default_questions
        if questions:
            with open(questions) as f:
                test_questions = [line.strip() for line in f if line.strip()]

        click.echo("🏁 nlp2sql Provider Benchmark")
        click.echo("=" * 35)
        click.echo(f"[STATS] Testing {len(test_providers)} providers")
        click.echo(f"❓ {len(test_questions)} questions")
        click.echo(f"🔄 {iterations} iterations each")
        click.echo()

        results: dict[str, _BenchmarkTarget] = {}

        for provider, config_arguments in test_providers.items():
            click.echo(f"🧪 Testing {labels[provider]}...")

            try:
                provider_config = ProviderConfig(**config_arguments)
                embedding_provider_type = benchmark_embedding_provider_type(embedding_provider)

                examples_payload = load_examples_payload(
                    file_path=examples_file,
                    inline_json=examples_json,
                    database_type=database_type,
                )
                example_store = await create_example_store_from_payload(
                    examples=examples_payload,
                    database_url=database_url,
                    schema_name=schema,
                    embedding_provider_type=embedding_provider_type,
                    api_key=embedding_api_key(provider_config),
                    provider_config=provider_config,
                )
                service = await create_and_initialize_service(
                    database_url=database_url,
                    provider_config=provider_config,
                    database_type=database_type,
                    schema_filters=filters,
                    schema_name=schema,
                    embedding_provider_type=embedding_provider_type,
                    example_store=example_store,
                )

                generate_sql = partial(
                    service.generate_sql, database_type=database_type, semantic_context=semantic_context
                )
                results[provider] = await _measure_benchmark_target(
                    generate_sql, test_questions, iterations, verbose=verbose
                )
                click.echo(results[provider].completed_line(labels[provider]))

            except Exception as e:
                click.echo(f"   [ERROR] {labels[provider]} failed: {e!s}")

        # Display results
        if output_file:
            try:
                with open(output_file, "w") as f:
                    json.dump({name: target.to_json() for name, target in results.items()}, f, indent=2)
                click.echo(f"[OK] Benchmark results saved to {output_file}")
            except Exception as e:
                click.echo(f"[ERROR] Failed to save results to {output_file}: {e!s}", err=True)
        else:
            click.echo("\n[STATS] Benchmark Results")
            click.echo("=" * 25)
            click.echo("A valid answer passed the checks; the SQL is not executed.")

            for provider, target in results.items():
                click.echo(f"\nAI: {labels[provider]}:")
                for line in target.result_lines():
                    click.echo(line)

            # Most valid answers, then the lowest average time; never the model's own confidence
            best_provider = _best_benchmark_target(results)
            if best_provider:
                click.echo(f"\n[BEST] Best performer: {labels[best_provider]}")

    asyncio.run(_benchmark())


@cli.group()
def cache():
    """Inspect or clear the caches nlp2sql keeps on disk."""
    pass


# The schema index, the record of the last refresh of the tables, and the temporary files
# a save interrupted by a crash leaves (see replace_files()). The .pkl files are those of
# 0.2.6 and earlier
SCHEMA_INDEX_FILES = (
    "schema_index.faiss",
    "schema_metadata.json",
    "schema_metadata.pkl",
    "refresh_state.json",
    "schema_index.faiss.tmp",
    "schema_metadata.json.tmp",
    "schema_metadata.pkl.tmp",
    "refresh_state.json.tmp",
)
EXAMPLE_INDEX_FILES = (
    "examples_index.faiss",
    "examples_metadata.json",
    "examples_metadata.pkl",
    "examples_index.faiss.tmp",
    "examples_metadata.json.tmp",
    # Those that could not be used, kept by the save that took their place
    "examples_index.faiss.damaged",
    "examples_metadata.json.damaged",
    "examples_metadata.pkl.damaged",
)
TABLES_CACHE_SUFFIXES = (".json", ".pkl")


@dataclass
class CacheFiles:
    """The caches found where the library writes them (see utils/storage.py)."""

    bases: list[Path]
    schema_indexes: list[Path]
    example_indexes: list[Path]
    tables_caches: list[Path]


def _index_directories(bases: list[Path], file_names: tuple[str, ...], names: Optional[list[str]]) -> list[Path]:
    """Directories holding an index: ``base/name`` for one database, else every subdirectory.

    For one database, the schema indexes built with schema filters are included: their
    directories are ``base/name-<digest of the filters>`` (see index_directory_name()).
    Without a database, the base itself is included: an ExampleStore created without a
    database_url writes its index there.
    """
    candidates: list[Path] = []
    for base in bases:
        if names is None:
            candidates.extend([base, *sorted(path for path in base.iterdir() if path.is_dir())])
            continue
        for name in names:
            candidates.append(base / name)
            candidates.extend(sorted(path for path in base.glob(f"{name}-*") if path.is_dir()))
    return [directory for directory in candidates if any((directory / f).is_file() for f in file_names)]


def _cached_schema_names(database_url: str, schema: str) -> list[str]:
    """The names the caches of ``schema`` are kept under, the one of its table list first.

    On MySQL and MariaDB "public" means the database of the URL, so that database has two.
    """
    if detect_database_type(database_url) is not DatabaseType.MYSQL:
        return [schema]
    from .adapters.mysql_repository import cached_schema_names

    return cached_schema_names(database_url, schema)


def find_cache_files(database_url: Optional[str] = None, schema: str = "public") -> CacheFiles:
    """Find schema indexes, example indexes and table caches, for one database or all."""
    embedding_bases = existing_data_directories(*EMBEDDINGS_LOCATION)
    example_bases = existing_data_directories(*EXAMPLES_LOCATION)
    index_names = None

    if database_url:
        schema_names = _cached_schema_names(database_url, schema)
        index_names = [index_directory_name(database_url, name) for name in schema_names]
        tables_dir = tables_cache_directory_name(database_url)
        tables_caches = [
            base / tables_dir / f"tables_cache_{schema_names[0]}{suffix}"
            for base in embedding_bases
            for suffix in TABLES_CACHE_SUFFIXES
        ]
        tables_caches = [path for path in tables_caches if path.is_file()]
    else:
        tables_caches = sorted(
            path
            for base in embedding_bases
            for suffix in TABLES_CACHE_SUFFIXES
            for path in base.glob(f"*/tables_cache_*{suffix}")
        )

    return CacheFiles(
        bases=embedding_bases + example_bases,
        schema_indexes=_index_directories(embedding_bases, SCHEMA_INDEX_FILES, index_names),
        example_indexes=_index_directories(example_bases, EXAMPLE_INDEX_FILES, index_names),
        tables_caches=tables_caches,
    )


def _size_of(paths: list[Path]) -> str:
    return _format_size(sum(path.stat().st_size for path in paths if path.is_file()))


def _echo_index_directories(title: str, directories: list[Path], file_names: tuple[str, ...]) -> None:
    click.echo(f"\n{title}: {len(directories) or 'none found'}")
    for directory in directories:
        files = [directory / name for name in file_names if (directory / name).is_file()]
        click.echo(f"   {directory.resolve()}: {', '.join(f.name for f in files)} ({_size_of(files)})")


def _echo_tables_caches(paths: list[Path]) -> None:
    click.echo(f"\nTable caches: {len(paths) or 'none found'}")
    for path in paths:
        if path.suffix == ".pkl":
            click.echo(f"   {path.resolve()}: written by nlp2sql 0.2.6 or earlier, no longer read ({_size_of([path])})")
            continue
        try:
            cache_data = read_json(path)
            created_at = cache_data.get("created_at")
            age = f", age: {(datetime.now() - created_at).total_seconds() / 3600:.1f}h" if created_at else ""
            tables = cache_data.get("table_count", 0)
            click.echo(f"   {path.resolve()}: {tables} tables (schema: {cache_data.get('schema_name', '?')}{age})")
        except Exception as e:
            click.echo(f"   {path.resolve()}: [ERROR] {e}")


def _delete_files(paths: list[Path], keep_directories: list[Path]) -> list[Path]:
    """Delete ``paths``, then their directory when it is left empty and is not a base directory."""
    deleted = []
    for path in paths:
        try:
            path.unlink()
        except OSError as e:
            click.echo(f"   [ERROR] Failed to delete {path}: {e}", err=True)
            continue
        deleted.append(path)
        parent = path.parent
        if parent not in keep_directories and not any(parent.iterdir()):
            parent.rmdir()
    return deleted


@cache.command("clear")
@click.option("--all", "clear_all", is_flag=True, help="Clear schema indexes, example indexes and table caches")
@click.option("--embeddings", is_flag=True, help="Clear schema and example indexes (rebuilt on the next connect)")
@click.option("--tables", is_flag=True, help="Clear table caches (re-read from the database on the next connect)")
@click.option("--queries", is_flag=True, help="Kept for compatibility: nlp2sql keeps no query cache on disk")
@click.option("--database-url", callback=validate_database_url, help="Clear only this database's caches")
@click.option(
    "--schema",
    default="public",
    show_default=True,
    help="Schema, used with --database-url (MySQL and MariaDB: public is the database of the URL)",
)
def cache_clear(  # noqa: PLR0913 — one keyword per option
    clear_all: bool, embeddings: bool, tables: bool, queries: bool, database_url: Optional[str], schema: str
):
    """Clear the caches nlp2sql keeps on disk.

    Examples:
        nlp2sql cache clear --tables       # Clear table caches only
        nlp2sql cache clear --embeddings   # Clear schema and example indexes
        nlp2sql cache clear --all --database-url postgresql://...   # One database only
    """
    if not any([clear_all, embeddings, tables, queries]):
        click.echo("[ERROR] Specify what to clear: --all, --embeddings, --tables or --queries", err=True)
        sys.exit(1)

    found = find_cache_files(database_url, schema)
    to_delete: list[Path] = []
    if clear_all or embeddings:
        for directories, names in (
            (found.schema_indexes, SCHEMA_INDEX_FILES),
            (found.example_indexes, EXAMPLE_INDEX_FILES),
        ):
            to_delete += [d / name for d in directories for name in names if (d / name).is_file()]
    if clear_all or tables:
        to_delete += found.tables_caches
    if queries:
        click.echo("Query cache: nlp2sql keeps no query cache on disk, nothing to clear")

    deleted = _delete_files(to_delete, found.bases)
    for path in deleted:
        click.echo(f"   Deleted: {path.resolve()}")
    if deleted:
        click.echo(f"[OK] Cleared {len(deleted)} cache file(s)")
    elif not to_delete:
        click.echo("No cache files found to clear")
    if len(deleted) < len(to_delete):
        sys.exit(1)


@cache.command("info")
@click.option("--database-url", callback=validate_database_url, help="Show only this database's caches")
@click.option(
    "--schema",
    default="public",
    show_default=True,
    help="Schema, used with --database-url (MySQL and MariaDB: public is the database of the URL)",
)
def cache_info(database_url: Optional[str], schema: str):
    """Show the caches nlp2sql keeps on disk, where they are and their size."""
    found = find_cache_files(database_url, schema)

    click.echo("[STATS] Cache Information")
    click.echo("=" * 25)
    if database_url:
        click.echo(f"Database: {mask_database_url(database_url)} (schema: {schema})")
    for env_var, *_ in (EMBEDDINGS_LOCATION, EXAMPLES_LOCATION):
        click.echo(f"{env_var}: {os.getenv(env_var) or 'not set (./, or its fallback)'}")

    _echo_index_directories("Schema indexes", found.schema_indexes, SCHEMA_INDEX_FILES)
    _echo_tables_caches(found.tables_caches)
    _echo_index_directories("Example indexes", found.example_indexes, EXAMPLE_INDEX_FILES)
    click.echo("\nQuery cache: none (nlp2sql does not cache generated queries on disk)")


def main():
    """Main CLI entry point."""
    cli()


if __name__ == "__main__":
    main()
