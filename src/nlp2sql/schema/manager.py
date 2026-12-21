"""Schema manager that coordinates all schema strategies."""

import hashlib
import json
import pickle
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from ..config.settings import settings
from ..core.entities import DatabaseType
from ..exceptions import SchemaException, SchemaNotFoundException
from ..ports.cache import CachePort
from ..ports.embedding_provider import EmbeddingProviderPort
from ..ports.schema_repository import SchemaRepositoryPort, TableInfo
from ..ports.schema_strategy import SchemaContext
from ..utils.logger import get_logger
from ..utils.storage import (
    EMBEDDINGS_LOCATION,
    SaveInProgressError,
    get_data_directory,
    index_directory_name,
    replace_files,
)
from .analyzer import RELEVANCE_THRESHOLD, SchemaAnalyzer
from .embedding_manager import SchemaEmbeddingManager
from .filters import filter_tables, schema_filters_key

logger = get_logger(__name__)

# No table is written in fewer tokens than this ("Table: t" and one column). A schema with
# more tables than the budget divided by it cannot fit, so it is not worth measuring.
_MIN_TABLE_TOKENS = 10

# The most tables chosen by relevance when the schema does not fit: the default max_tables of
# _find_relevant_tables(). Tables linked to them by a foreign key are added only when
# NLP2SQL_MAX_SCHEMA_TABLES is above it
_RELEVANT_TABLES = 10

# A score at or under this counts for nothing in the relevance step
_SCORE_FLOOR = 0.1

# Next to the schema index: the last refresh of the repository's tables is recorded in it
_REFRESH_STATE_FILE = "refresh_state.json"
# The schema index's metadata, where 0.2.5 and earlier recorded the last refresh
_METADATA_FILE = "schema_metadata.pkl"


def _digest(text: str) -> str:
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()[:12]


def _referenced_table(table: TableInfo, foreign_key: dict[str, Any]) -> str | None:
    """The table that a foreign key of ``table`` references, or None for a table of another schema.

    The PostgreSQL and MySQL repositories record its schema as ref_schema: without it, a key
    to crm.customers would name the customers table of the schema read. A key without
    ref_schema, as a repository of your own may give, is taken to reference a table of the
    same schema.
    """
    ref_schema = foreign_key.get("ref_schema")
    if ref_schema is not None and ref_schema != table.schema:
        return None
    return foreign_key.get("ref_table")


def _linked_tables(selected: Iterable[str], all_tables: dict[str, TableInfo]) -> tuple[set[str], dict[str, set[str]]]:
    """The tables one foreign key away from the selected ones, read from the foreign keys of ``all_tables``.

    Returns the tables that a selected table references, and every linked table outside the
    selection with the selected tables it is linked to. A foreign key to a table missing from
    ``all_tables`` (one the schema filters exclude) or of another schema links nothing.
    """
    chosen = set(selected)
    parents: set[str] = set()
    links: dict[str, set[str]] = {}
    for table in all_tables.values():
        for foreign_key in table.foreign_keys:
            ref_table = _referenced_table(table, foreign_key)
            if ref_table == table.name or ref_table not in all_tables:
                continue
            if table.name in chosen and ref_table not in chosen:
                parents.add(ref_table)
                links.setdefault(ref_table, set()).add(table.name)
            elif ref_table in chosen and table.name not in chosen:
                links.setdefault(table.name, set()).add(ref_table)
    return parents, links


def _relevance_key(query: str, database_type: DatabaseType, max_tables: int) -> str:
    """The key of the tables found for a question in the memory of a SchemaManager."""
    return f"{query}:{database_type.value}:{max_tables}"


def _fallback_tables(
    table_scores: dict[str, float], all_tables: list[TableInfo], max_tables: int
) -> list[tuple[str, float]]:
    """The tables to send when no table reached RELEVANCE_THRESHOLD, at most ``max_tables``.

    The tables that scored above the floor, best first; without any, the tables that other
    tables reference by a foreign key, the most referenced first. Ties go by name. A schema
    without foreign keys where no table scored gets none: tables picked by name alone would
    invite SQL that runs on the wrong tables.
    """
    scored = sorted(
        ((name, score) for name, score in table_scores.items() if score > _SCORE_FLOOR), key=lambda x: (-x[1], x[0])
    )
    if scored:
        return scored[:max_tables]
    names = {table.name for table in all_tables}
    referenced_by: dict[str, set[str]] = {}
    for table in all_tables:
        for foreign_key in table.foreign_keys:
            ref_table = _referenced_table(table, foreign_key)
            if ref_table != table.name and ref_table in names:
                referenced_by.setdefault(ref_table, set()).add(table.name)
    referenced = sorted(referenced_by, key=lambda name: (-len(referenced_by[name]), name))
    return [(name, 0.0) for name in referenced[:max_tables]]


def tables_refresh_due(database_url: str, schema_name: str) -> bool:
    """Whether SchemaManager.initialize() would refresh the repository's tables first.

    It does when no refresh is recorded with the schema index of this database and schema
    without filters (where SchemaManager keeps it whatever its filters: the repository's
    table cache serves them all), or the last one is older than NLP2SQL_SCHEMA_REFRESH_HOURS.
    Leaves no file behind (without NLP2SQL_EMBEDDINGS_DIR, get_data_directory() creates
    ./embeddings if it is missing and probes it with a file it removes, or creates its /tmp
    fallback when ./embeddings is not writable).
    """
    last_refresh = _read_last_refresh(_refresh_state_directory(database_url, schema_name))
    return last_refresh is None or datetime.now() - last_refresh > _refresh_interval()


def record_tables_refresh(database_url: str, schema_name: str) -> None:
    """Record a refresh of the repository's tables done just now, as SchemaManager records its own.

    For a caller that refreshes and reads the tables before it builds the service: the
    service's SchemaManager then finds them in the repository's cache instead of refreshing
    them again.
    """
    _write_last_refresh(_refresh_state_directory(database_url, schema_name), datetime.now(), _refresh_interval())


def _refresh_state_directory(database_url: str, schema_name: str) -> Path:
    return get_data_directory(*EMBEDDINGS_LOCATION) / index_directory_name(database_url, schema_name)


def _refresh_interval() -> timedelta:
    return timedelta(hours=settings.schema_refresh_interval_hours)


def _read_last_refresh(directory: Path) -> datetime | None:
    """Last refresh time recorded in a schema index directory.

    It is in refresh_state.json; in a directory where 0.2.5 or earlier recorded it, and
    0.2.6 has not yet, in the schema index's metadata.
    """
    state_file = directory / _REFRESH_STATE_FILE
    metadata_file = directory / _METADATA_FILE
    try:
        if state_file.exists():
            return datetime.fromisoformat(json.loads(state_file.read_text())["last_refresh"])
        if metadata_file.exists():
            with open(metadata_file, "rb") as f:
                last_refresh_str = pickle.load(f).get("last_refresh")
            if last_refresh_str:
                return datetime.fromisoformat(last_refresh_str)
    except Exception as e:
        logger.warning("Failed to load refresh state", error=str(e))
    return None


def _write_last_refresh(directory: Path, last_refresh: datetime, refresh_interval: timedelta) -> None:
    """Save the refresh time in refresh_state.json, in a schema index directory.

    A file of its own: the schema index's metadata, where 0.2.5 kept it, is written only
    with the index (rewriting it here could put an old copy next to a newer index). When
    another process is recording a refresh at the same time, this one does not.
    """
    state = {
        "last_refresh": last_refresh.isoformat(),
        "refresh_interval_hours": refresh_interval.total_seconds() / 3600,
    }
    try:
        directory.mkdir(parents=True, exist_ok=True)
        content = json.dumps(state).encode()
        replace_files([(directory / _REFRESH_STATE_FILE, lambda f: f.write(content))])
    except SaveInProgressError:
        logger.debug("Refresh state not saved: another process is saving it", path=str(directory))
    except Exception as e:
        logger.warning("Failed to save refresh state", error=str(e))


class SchemaManager:
    """Manages database schema with multiple optimization strategies."""

    def __init__(
        self,
        repository: SchemaRepositoryPort,
        cache: Optional[CachePort] = None,
        embedding_provider: Optional[EmbeddingProviderPort] = None,
        embedding_manager: Optional[SchemaEmbeddingManager] = None,
        analyzer: Optional[SchemaAnalyzer] = None,
        schema_filters: Optional[Dict[str, Any]] = None,
        schema_name: str = "public",
    ):
        """
        Initialize schema manager.

        Args:
            repository: Schema repository port
            cache: Optional cache port
            embedding_provider: Optional embedding provider (passed to children if not explicitly provided)
            embedding_manager: Optional embedding manager (will use embedding_provider if provided)
            analyzer: Optional schema analyzer (will use embedding_provider if provided)
            schema_filters: Optional schema filters
            schema_name: Database schema name (default: "public"). Used to isolate embeddings per schema.
        """
        self.repository = repository
        self.cache = cache
        self.embedding_provider = embedding_provider
        self.schema_name = schema_name

        self.schema_filters = schema_filters or {}
        self.included_schemas = self.schema_filters.get("include_schemas", None)
        self.excluded_schemas = self.schema_filters.get("exclude_schemas", [])
        self.included_tables = self.schema_filters.get("include_tables", None)
        self.excluded_tables = self.schema_filters.get("exclude_tables", [])
        self.exclude_system_tables = self.schema_filters.get("exclude_system_tables", True)
        # Added to the keys of the cache, which callers may share between managers
        filters_key = schema_filters_key(self.schema_filters)
        self._cache_suffix = f":{_digest(filters_key)}" if filters_key else ""

        if embedding_manager is None:
            # The index holds only the tables the filters keep: filters that keep other
            # tables have an index of their own
            self.embedding_manager = SchemaEmbeddingManager(
                database_url=repository.database_url,
                embedding_provider=embedding_provider,
                cache=cache,
                schema_name=schema_name,
                schema_filters=self.schema_filters,
            )
            # The last refresh of the repository's tables, whose cache all filters share,
            # stays where tables_refresh_due() looks for it: next to the index without filters
            self._refresh_state_dir = self.embedding_manager.index_path.parent / index_directory_name(
                repository.database_url, schema_name
            )
        else:
            self.embedding_manager = embedding_manager
            self._refresh_state_dir = self.embedding_manager.index_path
        # Only the index built here is kept in line with the tables: one given to the
        # manager may serve other schema filters as well
        self._owns_index = embedding_manager is None

        if analyzer is None:
            self.analyzer = SchemaAnalyzer(embedding_provider=embedding_provider)
        else:
            self.analyzer = analyzer

        self.max_schema_tokens = settings.max_schema_tokens
        self.max_schema_tables = settings.max_schema_tables
        self.cache_enabled = settings.schema_cache_enabled
        self.refresh_interval = timedelta(hours=settings.schema_refresh_interval_hours)

        self._last_refresh = None
        # Set when the caller refreshed the repository's tables just before initialize()
        self._refreshed_before_initialize = False
        # Set by initialize(): refresh_schema() then brings the schema index up to date
        self._database_type: DatabaseType | None = None
        self._schema_cache = {}
        self._table_relevance_cache = {}
        # The tables to send for a question that found none, under its key in
        # _table_relevance_cache: what find_relevant_tables() returns does not change
        self._fallback_by_key: dict[str, list[tuple[str, float]]] = {}

        self._load_refresh_state_early()

    async def initialize(self, database_type: DatabaseType) -> None:
        """Initialize schema manager with database schema.

        Refreshes the repository's tables when it is due, reads the tables the schema
        filters keep, and brings the schema index built by the manager in line with them
        (SchemaEmbeddingManager.sync_schema_elements()): tables added or changed since it
        was built are embedded, in one call to the embedding provider, and dropped tables
        leave it. A failure to read the tables is logged when a schema index is on disk,
        and a failure to embed them when the index held elements: the old index is then
        used. Otherwise they are raised. A schema index given to the manager is only built
        when it is empty, as before.
        """
        try:
            index_existed = self._index_has_elements()
            await self._refresh_schema_if_needed()
            self._keep_refresh_state()

            try:
                tables = await self._get_cached_tables()
            except Exception as e:
                if not (self.embedding_manager.index_path / "schema_index.faiss").exists():
                    raise
                # As before 0.2.6, a start with a schema index needs no database
                logger.warning("Failed to read the tables: the schema index is not brought up to date", error=str(e))
                tables = None

            if tables is not None:
                if self._owns_index:
                    await self._sync_index(tables, database_type, raise_errors=not index_existed)
                elif not index_existed:
                    await self.embedding_manager.add_schema_elements(self._schema_elements(tables), database_type)
            self._database_type = database_type

            if index_existed and self.embedding_provider:
                try:
                    # Encoding a dummy text here cost one paid request per start
                    # with remote providers; warmup() does nothing for them.
                    await self.embedding_provider.warmup()
                except Exception as e:
                    logger.warning("Embedding provider warmup failed", error=str(e))

            logger.info("Schema manager initialized", tables=None if tables is None else len(tables))

        except SchemaNotFoundException:
            raise
        except Exception as e:
            logger.error("Failed to initialize schema manager", error=str(e))
            raise SchemaException(f"Schema initialization failed: {e!s}")

    def _index_has_elements(self) -> bool:
        index = self.embedding_manager.index
        return index is not None and index.ntotal > 0

    @staticmethod
    def _schema_elements(tables: list[TableInfo]) -> list[dict[str, Any]]:
        """The schema elements of ``tables`` that the schema index holds: each table, then its columns."""
        schema_elements = []
        for table in tables:
            schema_elements.append(
                {
                    "type": "table",
                    "name": table.name,
                    "description": table.description or f"Table {table.name}",
                    "columns": [{"name": col["name"], "type": col["type"]} for col in table.columns],
                    "foreign_keys": table.foreign_keys,
                    "primary_keys": table.primary_keys,
                }
            )

            for column in table.columns:
                schema_elements.append(
                    {
                        "type": "column",
                        "name": column["name"],
                        "table_name": table.name,
                        "data_type": column["type"],
                        "nullable": column.get("nullable", True),
                        "description": column.get("description", "") or f"Column {column['name']} in {table.name}",
                    }
                )
        return schema_elements

    async def _sync_index(self, tables: list[TableInfo], database_type: DatabaseType, *, raise_errors: bool) -> None:
        """Bring the schema index in line with ``tables`` (see SchemaEmbeddingManager.sync_schema_elements()).

        With ``raise_errors`` false a failure is logged instead, and the old index kept: the
        tables it holds no vector for are matched by their text until the next start or
        refresh_schema() tries again.
        """
        try:
            await self.embedding_manager.sync_schema_elements(self._schema_elements(tables), database_type)
        except Exception as e:
            if raise_errors:
                raise
            indexed = self.embedding_manager.schema_to_id
            missing = [table for table in tables if f"{database_type.value}:table:{table.name}" not in indexed]
            logger.warning(
                "Failed to bring the schema index up to date: the old index is kept, and the tables it holds "
                "no vector for are matched by their text until the next start or refresh_schema()",
                tables_without_vector=len(missing),
                error=str(e),
            )
        # Relevance found with the old index is not served again
        self._table_relevance_cache.clear()

    async def get_optimal_schema_context(
        self, query: str, database_type: DatabaseType, max_tokens: Optional[int] = None
    ) -> str:
        """Get optimal schema context for a query."""
        max_tokens = max_tokens or self.max_schema_tokens

        cache_key = (
            f"schema_context:{query}:{database_type.value}:{max_tokens}:{self.max_schema_tables}{self._cache_suffix}"
        )
        if self.cache_enabled and self.cache:
            cached_context = await self.cache.get(cache_key)
            if cached_context:
                return cached_context

        relevant_tables = await self._find_relevant_tables(query, database_type)

        context = SchemaContext(
            query=query,
            max_tokens=max_tokens,
            database_type=database_type.value,
            include_samples=False,
            include_indexes=True,
        )

        # The bulk table list loaded at initialization already holds columns, keys and
        # descriptions; asking the repository again cost several queries per table, each
        # on a fresh connection (one per operation by design, see issue #35). It is also
        # the list the schema filters keep: a table outside it is neither loaded nor sent.
        cached_tables = {table.name: table for table in await self._get_cached_tables()}

        table_details = []
        for table_name, relevance_score in relevant_tables:
            table_info = cached_tables.get(table_name)
            if table_info is None:
                logger.debug("Relevant table not in the filtered table list, left out", table=table_name)
                continue
            table_dict = self._table_info_to_dict(table_info)
            table_dict["relevance_score"] = relevance_score
            table_details.append(table_dict)

        table_details = self._with_the_rest_if_it_fits(context, table_details, cached_tables)
        if len(table_details) < len(cached_tables):
            if not table_details:
                table_details = self._fallback_table_details(query, database_type, cached_tables)
            table_details = self._with_linked_tables(context, table_details, cached_tables)

        schema_context = await self.analyzer.build_context(context, table_details)

        estimated_tokens = len(schema_context) // 4  # Rough estimation
        if estimated_tokens > max_tokens:
            schema_dict = {table["name"]: table for table in table_details}
            schema_context = await self.analyzer.compress_schema(schema_dict, max_tokens)

        if self.cache_enabled and self.cache:
            await self.cache.set(cache_key, schema_context)

        return schema_context

    def _with_the_rest_if_it_fits(
        self,
        context: SchemaContext,
        relevant: list[dict[str, Any]],
        all_tables: dict[str, TableInfo],
    ) -> list[dict[str, Any]]:
        """Add the tables that scored too low, when the whole schema fits in the budget.

        Relevance decides what to leave out when something has to be left out. A question
        often needs a table it does not name ("revenue" lives in order_items), and the score
        of that table is low; on a schema that fits whole, dropping it only hides from the
        model what it needs. The relevant tables stay first, and the others follow by name,
        whatever order the repository lists them in.
        """
        if len(all_tables) * _MIN_TABLE_TOKENS > context.max_tokens:
            return relevant

        already = {table["name"] for table in relevant}
        rest = []
        for name, table_info in sorted(all_tables.items()):
            if name not in already:
                table_dict = self._table_info_to_dict(table_info)
                table_dict["relevance_score"] = RELEVANCE_THRESHOLD
                rest.append(table_dict)

        if rest and self.analyzer.fits_token_budget(context, relevant + rest):
            return relevant + rest
        return relevant

    def _fallback_table_details(
        self, query: str, database_type: DatabaseType, all_tables: dict[str, TableInfo]
    ) -> list[dict[str, Any]]:
        """The tables to send for a question that found none, when the schema does not fit whole.

        Without them the schema part of the prompt has no table at all. _find_relevant_tables()
        keeps them aside, under the key of the tables it found, so a cached selection gets the
        same ones as a new one.
        """
        closest = []
        for table_name, score in self._fallback_by_key.get(_relevance_key(query, database_type, _RELEVANT_TABLES), []):
            table_info = all_tables.get(table_name)
            if table_info is None:
                continue
            table_dict = self._table_info_to_dict(table_info)
            table_dict["relevance_score"] = max(score, RELEVANCE_THRESHOLD)
            closest.append(table_dict)
        if closest:
            logger.warning(
                "No table scored high enough for the question; the closest ones are sent",
                tables=[table["name"] for table in closest],
            )
        return closest

    def _with_linked_tables(
        self,
        context: SchemaContext,
        selected: list[dict[str, Any]],
        all_tables: dict[str, TableInfo],
    ) -> list[dict[str, Any]]:
        """Add the tables one foreign key away from the selected ones, up to NLP2SQL_MAX_SCHEMA_TABLES.

        For a schema that does not fit whole. A join often needs a table that no word of the
        question names (the amounts of "revenue by store" live in order_items, which links
        orders to products), and the relevance score cannot find it. The ranking reads only
        the selected tables, their scores and the foreign keys of the filtered table list, so
        a cached selection gets the same tables as a new one: first the tables a selected
        table references, then those named after a selected table (order_items for orders),
        by that table's score, then those linked to more selected tables, then by name. A
        table that does not fit in the budget left by the ones before it is skipped, so no
        selected table is ever compressed to make room.
        """
        scores = {table["name"]: table["relevance_score"] for table in selected}
        if not scores or self.max_schema_tables <= _RELEVANT_TABLES or len(selected) >= self.max_schema_tables:
            return selected

        parents, links = _linked_tables(scores.keys(), all_tables)
        candidates = sorted(
            links,
            key=lambda name: (
                name not in parents,
                -self._score_of_namesake(name, links[name], scores),
                -len(links[name]),
                name,
            ),
        )

        tokens = 10 + sum(self.analyzer.table_tokens(context, table) for table in selected)  # as build_context()
        linked_tables = []
        for name in candidates:
            if len(selected) + len(linked_tables) >= self.max_schema_tables:
                break
            table_dict = self._table_info_to_dict(all_tables[name])
            table_tokens = self.analyzer.table_tokens(context, table_dict)
            if tokens + table_tokens > context.max_tokens:
                continue
            table_dict["relevance_score"] = RELEVANCE_THRESHOLD
            linked_tables.append(table_dict)
            tokens += table_tokens
        return selected + linked_tables

    def _score_of_namesake(self, name: str, linked: set[str], scores: dict[str, float]) -> float:
        """The best score of the tables in ``linked`` whose name, plural or singular, and "_" start ``name``."""
        lowered = name.lower()
        best = 0.0
        for table_name in linked:
            plural = table_name.lower()
            # _normalize_word() cuts "es" off every plural (stores gives stor), so the name
            # itself and the name without its last "s" count too
            stems = {self.analyzer._normalize_word(plural), plural, plural.removesuffix("s")}
            if any(stem and lowered.startswith(f"{stem}_") for stem in stems):
                best = max(best, scores[table_name])
        return best

    async def find_relevant_tables(
        self, query: str, database_type: DatabaseType, max_tables: int = 10
    ) -> List[Tuple[str, float]]:
        """Find tables most relevant to a query."""
        return await self._find_relevant_tables(query, database_type, max_tables)

    async def get_table_relationships(self, table_name: str, database_type: DatabaseType) -> List[Dict[str, Any]]:
        """Get relationships for a table, with the tables the schema filters keep."""
        kept = {table.name for table in await self._get_cached_tables()}

        # Get direct relationships from repository
        related_tables = [table for table in await self.repository.get_related_tables(table_name) if table.name in kept]

        # Find semantically related tables
        semantic_relations = await self.embedding_manager.find_related_tables(
            table_name, database_type, only_tables=kept
        )

        # Combine and deduplicate
        all_relations = {}

        # Add direct relationships
        for table in related_tables:
            all_relations[table.name] = {
                "name": table.name,
                "relationship_type": "foreign_key",
                "confidence": 1.0,
                "metadata": {"direct": True},
            }

        # Add semantic relationships
        for rel_table, confidence in semantic_relations:
            if rel_table not in all_relations and rel_table in kept:
                all_relations[rel_table] = {
                    "name": rel_table,
                    "relationship_type": "semantic",
                    "confidence": confidence,
                    "metadata": {"semantic": True},
                }

        return list(all_relations.values())

    async def analyze_query_complexity(self, query: str) -> Dict[str, Any]:
        """Analyze query complexity and suggest optimization strategies."""
        # Use embedding search to find similar queries
        similar_elements = await self.embedding_manager.search_similar(query, top_k=5)

        # Analyze query tokens
        query_tokens = self.analyzer.tokenize(query)

        # Estimate complexity
        complexity_score = self._estimate_complexity(query, query_tokens)

        # Suggest strategies
        strategies = self._suggest_strategies(complexity_score, len(similar_elements))

        return {
            "complexity_score": complexity_score,
            "token_count": len(query_tokens),
            "similar_elements": len(similar_elements),
            "suggested_strategies": strategies,
            "analyzed_at": datetime.now().isoformat(),
        }

    async def refresh_schema(self) -> None:
        """Manually refresh schema cache.

        Drops the repository's cached tables and the manager's own caches. After
        initialize(), the tables are then read again (from the database, with the built-in
        repositories) and the schema index built by the manager is brought in line with
        them, which embeds new and changed tables with the embedding provider. A failure
        there is logged, and the old index kept.
        """
        await self._refresh_tables()
        if self._database_type is None or not self._owns_index:
            return
        try:
            tables = await self._get_cached_tables()
        except Exception as e:
            logger.warning("Failed to read the tables: the schema index is not brought up to date", error=str(e))
            return
        await self._sync_index(tables, self._database_type, raise_errors=False)

    async def _refresh_tables(self) -> None:
        """Refresh the repository's tables, and drop what the manager cached of them."""
        await self.repository.refresh_schema()
        self._record_refresh()

        if self.cache:
            # Clear schema-related cache keys
            pass  # Implementation depends on cache implementation

        self._schema_cache.clear()
        self._table_relevance_cache.clear()
        self._fallback_by_key.clear()

        logger.info("Schema refreshed")

    async def get_tables(self) -> List[TableInfo]:
        """Get all tables (filtered and cached).

        Returns the current set of tables after applying schema filters.
        Tables are cached in memory for the lifetime of the SchemaManager instance.
        Call refresh_schema() to clear the cache and fetch fresh data.
        """
        return await self._get_cached_tables()

    async def _get_cached_tables(self) -> List[TableInfo]:
        """Internal: get tables from cache or fetch from repository."""
        cache_key = "_all_tables"
        if cache_key not in self._schema_cache:
            tables = await self.repository.get_tables()
            tables = self._apply_schema_filters(tables)
            self._schema_cache[cache_key] = tables
            logger.debug("Tables cached", count=len(tables))
        return self._schema_cache[cache_key]

    async def _find_relevant_tables(
        self, query: str, database_type: DatabaseType, max_tables: int = 10
    ) -> List[Tuple[str, float]]:
        """Find relevant tables using multiple strategies including batch scoring.

        Uses batch scoring when analyzing multiple tables to minimize API calls. Only the
        tables the schema filters keep are found, whatever the schema index holds: an index
        built with other filters (or none, before 0.2.5) may hold the others.
        """
        # Check in-memory cache first (faster than external cache)
        mem_cache_key = _relevance_key(query, database_type, max_tables)
        if mem_cache_key in self._table_relevance_cache:
            logger.debug("Table relevance cache hit", query=query[:50])
            return self._table_relevance_cache[mem_cache_key]

        # Clear analyzer's query embedding cache at the start of each new query
        # This prevents unbounded memory growth while enabling per-query caching
        self.analyzer.clear_query_embedding_cache()

        all_tables = await self._get_cached_tables()
        kept = {table.name for table in all_tables}

        # Check external cache (Redis, etc.)
        cache_key = f"relevant_tables:{query}:{database_type.value}:{max_tables}{self._cache_suffix}"
        if self.cache_enabled and self.cache:
            cached_tables = [(name, score) for name, score in await self.cache.get(cache_key) or [] if name in kept]
            # None of them left, as when the tables found were dropped since: found again, so
            # that the tables sent in their place are the same as for a new selection
            if cached_tables:
                # Also store in memory cache for faster repeated access
                self._table_relevance_cache[mem_cache_key] = cached_tables
                return cached_tables

        # Strategy 1: Embedding similarity (uses FAISS index)
        # Use search_similar_with_embedding to capture query_embedding for reuse downstream.
        # Only elements of the kept tables are searched, so those of other tables take no
        # place among the top_k
        embedding_results, query_embedding = await self.embedding_manager.search_similar_with_embedding(
            query, top_k=max_tables * 2, database_type=database_type, only_tables=kept
        )

        table_scores = self._embedding_table_scores(embedding_results, kept)

        # Strategy 2: Batch schema analysis
        # Identify tables to analyze with batch scoring
        query_tokens = set(self.analyzer.tokenize(query.lower()))
        normalized_query_tokens = {self.analyzer._normalize_word(t) for t in query_tokens}

        tables_to_analyze = []
        for table in all_tables:
            table_name_tokens = set(self.analyzer.tokenize(table.name.lower()))
            normalized_table_tokens = {self.analyzer._normalize_word(t) for t in table_name_tokens}
            has_token_match = bool(query_tokens & table_name_tokens) or bool(
                normalized_query_tokens & normalized_table_tokens
            )

            # Analyze if: has token match OR (not in results AND we need more)
            should_analyze = has_token_match or (table.name not in table_scores and len(table_scores) < max_tables * 2)

            if should_analyze:
                tables_to_analyze.append(table)

        # Use batch scoring for all tables to analyze (single API call)
        if tables_to_analyze:
            scored_tables = await self._score_tables(query, tables_to_analyze, database_type, query_embedding)

            for table_dict, score in scored_tables:
                if score > _SCORE_FLOOR:
                    table_name = table_dict["name"]
                    table_scores[table_name] = max(table_scores.get(table_name, 0), score)

        # Separate exact matches (score >= 1.0) to ensure they come first
        exact_matches = [(name, score) for name, score in table_scores.items() if score >= 1.0]
        other_matches = [(name, score) for name, score in table_scores.items() if score < 1.0]

        # Ties go by name, not by the order in which the repository listed the tables
        exact_matches.sort(key=lambda x: (-x[1], x[0]))
        other_matches.sort(key=lambda x: (-x[1], x[0]))

        # Combine: exact matches first, then others
        sorted_tables = exact_matches + other_matches

        relevant_tables = []
        for table_name, score in sorted_tables:
            if score >= RELEVANCE_THRESHOLD and len(relevant_tables) < max_tables:
                relevant_tables.append((table_name, score))

        # For a question that found no table, get_optimal_schema_context() sends these instead
        # when the schema does not fit whole. An empty result is never served from the cache
        # port, so a cached selection gets them too
        self._fallback_by_key[mem_cache_key] = (
            [] if relevant_tables else _fallback_tables(table_scores, all_tables, max_tables)
        )

        # Store in memory cache (always enabled, for repeated queries in same session)
        self._table_relevance_cache[mem_cache_key] = relevant_tables

        if self.cache_enabled and self.cache:
            await self.cache.set(cache_key, relevant_tables)

        return relevant_tables

    async def _score_tables(
        self, query: str, tables: list[TableInfo], database_type: DatabaseType, query_embedding: np.ndarray
    ) -> list[tuple[dict[str, Any], float]]:
        """Score ``tables`` for ``query`` in batch, with the vectors of the schema index.

        A table the index holds no vector for (it could not be brought up to date) is
        scored by its text: embedding it here cost one request per table and question.
        """
        table_dicts = [self._table_info_to_dict(t) for t in tables]

        # Fetch precomputed embeddings from FAISS for tables being analyzed (zero API calls)
        precomputed_element_embeddings = await self.embedding_manager.get_table_embeddings(
            [t.name for t in tables], database_type, encode_missing=False
        )

        # Prepare query embedding for reuse (avoid redundant API call in analyzer)
        precomputed_query_emb: Optional[np.ndarray] = None
        if query_embedding.size > 0:
            precomputed_query_emb = query_embedding

        # Batch score all tables (uses precomputed embeddings — zero additional API calls)
        with_vector = [t for t in table_dicts if t["name"] in precomputed_element_embeddings]
        without_vector = [t for t in table_dicts if t["name"] not in precomputed_element_embeddings]
        scored_tables = []
        if with_vector:
            scored_tables += await self.analyzer.score_relevance_batch(
                query,
                with_vector,
                use_semantic=True,
                precomputed_query_embedding=precomputed_query_emb,
                precomputed_element_embeddings=precomputed_element_embeddings,
            )
        if without_vector:
            scored_tables += await self.analyzer.score_relevance_batch(query, without_vector, use_semantic=False)
        return scored_tables

    @staticmethod
    def _embedding_table_scores(
        embedding_results: list[tuple[dict[str, Any], float]], kept: set[str]
    ) -> dict[str, float]:
        """The best score of each kept table among the embedding hits of it and of its columns.

        A table outside ``kept`` scores nothing, even when its hit is in the results.
        """
        table_scores: dict[str, float] = {}
        for element, score in embedding_results:
            if element.get("type") == "table":
                table_name, weighted = element.get("name"), score
            elif element.get("type") == "column":
                # Column relevance contributes to table relevance
                table_name, weighted = element.get("table_name"), score * 0.8
            else:
                continue
            if table_name in kept:
                table_scores[table_name] = max(table_scores.get(table_name, 0), weighted)
        return table_scores

    async def _refresh_schema_if_needed(self) -> None:
        """Refresh schema if the refresh interval has passed."""
        if self._refreshed_before_initialize:
            # Once is enough, even with NLP2SQL_SCHEMA_REFRESH_HOURS=0
            self._refreshed_before_initialize = False
            return

        if self._last_refresh is None:
            self._last_refresh = self._load_refresh_state()

        if self._last_refresh is None or datetime.now() - self._last_refresh > self.refresh_interval:
            await self._refresh_tables()

    def _load_refresh_state_early(self) -> None:
        """Load refresh state early in initialization if one is recorded."""
        self._last_refresh = self._load_refresh_state()

    def _load_refresh_state(self) -> Optional[datetime]:
        """Load last refresh time from the refresh state file."""
        return _read_last_refresh(self._refresh_state_dir)

    def _save_refresh_state(self) -> None:
        """Save refresh state to the refresh state file."""
        if self._last_refresh is None:
            return
        _write_last_refresh(self._refresh_state_dir, self._last_refresh, self.refresh_interval)

    def _keep_refresh_state(self) -> None:
        """Record in refresh_state.json a refresh time read from the schema index's metadata.

        Where 0.2.5 or earlier recorded it: a sync of the index writes that file again, without it.
        """
        if self._last_refresh is not None and not (self._refresh_state_dir / _REFRESH_STATE_FILE).exists():
            self._save_refresh_state()

    def _record_refresh(self) -> None:
        """Record a refresh of the repository's tables done just now."""
        self._last_refresh = datetime.now()
        self._save_refresh_state()

    def _record_refresh_before_initialize(self) -> None:
        """Record a refresh of the repository's tables that the caller has just done.

        create_and_initialize_service() refreshes them, when initialize() would, before it
        reads them to check the schema: initialize() then skips its own refresh and reads
        them from the repository's cache.
        """
        self._record_refresh()
        self._refreshed_before_initialize = True

    def _table_info_to_dict(self, table_info: TableInfo) -> Dict[str, Any]:
        """Convert TableInfo to dictionary."""
        return {
            "name": table_info.name,
            "type": "table",
            "description": table_info.description,
            "columns": table_info.columns,
            "primary_keys": table_info.primary_keys,
            "foreign_keys": table_info.foreign_keys,
            "indexes": table_info.indexes,
            "row_count": table_info.row_count,
            "size_bytes": table_info.size_bytes,
        }

    def _estimate_complexity(self, query: str, query_tokens: List[str]) -> float:
        """Estimate query complexity on a scale of 0-1."""
        complexity_indicators = {
            "length": len(query_tokens) / 20,  # Normalize by expected length
            "joins": len([t for t in query_tokens if "join" in t.lower()]) * 0.2,
            "aggregations": len(
                [t for t in query_tokens if t.lower() in ["sum", "count", "avg", "max", "min", "group"]]
            )
            * 0.15,
            "subqueries": query.lower().count("select") * 0.1,
            "conditions": len([t for t in query_tokens if t.lower() in ["where", "having", "and", "or"]]) * 0.1,
        }

        return min(sum(complexity_indicators.values()), 1.0)

    def _suggest_strategies(self, complexity_score: float, similar_elements: int) -> List[str]:
        """Suggest optimization strategies based on complexity."""
        strategies = []

        if complexity_score > 0.7:
            strategies.append("high_complexity_optimization")
            strategies.append("schema_compression")

        if complexity_score > 0.5:
            strategies.append("relevance_filtering")

        if similar_elements > 3:
            strategies.append("example_based_generation")

        if similar_elements < 2:
            strategies.append("schema_exploration")

        return strategies

    def _apply_schema_filters(self, tables: List[TableInfo]) -> List[TableInfo]:
        """Apply schema filters to table list."""
        filtered_tables = filter_tables(
            tables,
            include_schemas=self.included_schemas,
            exclude_schemas=self.excluded_schemas,
            include_tables=self.included_tables,
            exclude_tables=self.excluded_tables,
            exclude_system_tables=self.exclude_system_tables,
        )

        logger.info(
            "Schema filtering applied",
            original_count=len(tables),
            filtered_count=len(filtered_tables),
            filters=self.schema_filters,
        )

        return filtered_tables
