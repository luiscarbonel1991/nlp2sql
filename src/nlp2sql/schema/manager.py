"""Schema manager that coordinates all schema strategies."""

import hashlib
import pickle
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
from ..utils.storage import EMBEDDINGS_LOCATION, get_data_directory, index_directory_name
from .analyzer import RELEVANCE_THRESHOLD, SchemaAnalyzer
from .embedding_manager import SchemaEmbeddingManager
from .filters import filter_tables, schema_filters_key

logger = get_logger(__name__)

# No table is written in fewer tokens than this ("Table: t" and one column). A schema with
# more tables than the budget divided by it cannot fit, so it is not worth measuring.
_MIN_TABLE_TOKENS = 10

# Next to the schema index: the last refresh of the repository's tables is recorded in it
_METADATA_FILE = "schema_metadata.pkl"


def _digest(text: str) -> str:
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()[:12]


def tables_refresh_due(database_url: str, schema_name: str) -> bool:
    """Whether SchemaManager.initialize() would refresh the repository's tables first.

    It does when no refresh is recorded with the schema index of this database and schema
    without filters (where SchemaManager keeps it whatever its filters: the repository's
    table cache serves them all), or the last one is older than NLP2SQL_SCHEMA_REFRESH_HOURS.
    Leaves no file behind (without NLP2SQL_EMBEDDINGS_DIR, get_data_directory() creates
    ./embeddings if it is missing and probes it with a file it removes, or creates its /tmp
    fallback when ./embeddings is not writable).
    """
    last_refresh = _read_last_refresh(_schema_metadata_file(database_url, schema_name))
    return last_refresh is None or datetime.now() - last_refresh > _refresh_interval()


def record_tables_refresh(database_url: str, schema_name: str) -> None:
    """Record a refresh of the repository's tables done just now, as SchemaManager records its own.

    For a caller that refreshes and reads the tables before it builds the service: the
    service's SchemaManager then finds them in the repository's cache instead of refreshing
    them again.
    """
    _write_last_refresh(_schema_metadata_file(database_url, schema_name), datetime.now(), _refresh_interval())


def _schema_metadata_file(database_url: str, schema_name: str) -> Path:
    return get_data_directory(*EMBEDDINGS_LOCATION) / index_directory_name(database_url, schema_name) / _METADATA_FILE


def _refresh_interval() -> timedelta:
    return timedelta(hours=settings.schema_refresh_interval_hours)


def _read_last_refresh(metadata_file: Path) -> datetime | None:
    """Last refresh time from a metadata file."""
    if not metadata_file.exists():
        return None

    try:
        with open(metadata_file, "rb") as f:
            metadata = pickle.load(f)
            last_refresh_str = metadata.get("last_refresh")
            if last_refresh_str:
                return datetime.fromisoformat(last_refresh_str)
    except Exception as e:
        logger.warning("Failed to load refresh state", error=str(e))
    return None


def _write_last_refresh(metadata_file: Path, last_refresh: datetime, refresh_interval: timedelta) -> None:
    """Save the refresh time in a metadata file, keeping what else it holds."""
    try:
        metadata = {}
        if metadata_file.exists():
            with open(metadata_file, "rb") as f:
                metadata = pickle.load(f)

        metadata["last_refresh"] = last_refresh.isoformat()
        metadata["refresh_interval_hours"] = refresh_interval.total_seconds() / 3600

        metadata_file.parent.mkdir(parents=True, exist_ok=True)
        with open(metadata_file, "wb") as f:
            pickle.dump(metadata, f)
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
            self._refresh_state_file = (
                self.embedding_manager.index_path.parent
                / index_directory_name(repository.database_url, schema_name)
                / _METADATA_FILE
            )
        else:
            self.embedding_manager = embedding_manager
            self._refresh_state_file = self.embedding_manager.index_path / _METADATA_FILE

        if analyzer is None:
            self.analyzer = SchemaAnalyzer(embedding_provider=embedding_provider)
        else:
            self.analyzer = analyzer

        self.max_schema_tokens = settings.max_schema_tokens
        self.cache_enabled = settings.schema_cache_enabled
        self.refresh_interval = timedelta(hours=settings.schema_refresh_interval_hours)

        self._last_refresh = None
        # Set when the caller refreshed the repository's tables just before initialize()
        self._refreshed_before_initialize = False
        self._schema_cache = {}
        self._table_relevance_cache = {}

        self._load_refresh_state_early()

    async def initialize(self, database_type: DatabaseType) -> None:
        """Initialize schema manager with database schema."""
        try:
            index_file = self.embedding_manager.index_path / "schema_index.faiss"
            metadata_file = self.embedding_manager.index_path / "schema_metadata.pkl"

            if index_file.exists() and metadata_file.exists():
                try:
                    with open(metadata_file, "rb") as f:
                        metadata = pickle.load(f)
                        existing_elements = len(metadata.get("id_to_schema", {}))

                    if existing_elements > 0:
                        logger.info(
                            "Schema index already exists, skipping full initialization",
                            elements=existing_elements,
                        )
                        await self._refresh_schema_if_needed()
                        if self.embedding_provider:
                            try:
                                # Encoding a dummy text here cost one paid request per start
                                # with remote providers; warmup() does nothing for them.
                                await self.embedding_provider.warmup()
                            except Exception as e:
                                logger.warning("Embedding provider warmup failed", error=str(e))
                        return
                except Exception as e:
                    logger.warning("Failed to check existing index, proceeding with full initialization", error=str(e))

            await self._refresh_schema_if_needed()

            tables = await self.repository.get_tables()

            tables = self._apply_schema_filters(tables)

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

            await self.embedding_manager.add_schema_elements(schema_elements, database_type)

            logger.info("Schema manager initialized", tables=len(tables), elements=len(schema_elements))

        except SchemaNotFoundException:
            raise
        except Exception as e:
            logger.error("Failed to initialize schema manager", error=str(e))
            raise SchemaException(f"Schema initialization failed: {e!s}")

    async def get_optimal_schema_context(
        self, query: str, database_type: DatabaseType, max_tokens: Optional[int] = None
    ) -> str:
        """Get optimal schema context for a query."""
        max_tokens = max_tokens or self.max_schema_tokens

        cache_key = f"schema_context:{query}:{database_type.value}:{max_tokens}{self._cache_suffix}"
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
        model what it needs. The relevant tables stay first.
        """
        if len(all_tables) * _MIN_TABLE_TOKENS > context.max_tokens:
            return relevant

        already = {table["name"] for table in relevant}
        rest = []
        for name, table_info in all_tables.items():
            if name not in already:
                table_dict = self._table_info_to_dict(table_info)
                table_dict["relevance_score"] = RELEVANCE_THRESHOLD
                rest.append(table_dict)

        if rest and self.analyzer.fits_token_budget(context, relevant + rest):
            return relevant + rest
        return relevant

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
        """Manually refresh schema cache."""
        await self.repository.refresh_schema()
        self._record_refresh()

        if self.cache:
            # Clear schema-related cache keys
            pass  # Implementation depends on cache implementation

        self._schema_cache.clear()
        self._table_relevance_cache.clear()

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
        mem_cache_key = f"{query}:{database_type.value}:{max_tables}"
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
            cached_tables = await self.cache.get(cache_key)
            if cached_tables:
                cached_tables = [(name, score) for name, score in cached_tables if name in kept]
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
            table_dicts = [self._table_info_to_dict(t) for t in tables_to_analyze]

            # Fetch precomputed embeddings from FAISS for tables being analyzed (zero API calls)
            table_names_to_analyze = [t.name for t in tables_to_analyze]
            precomputed_element_embeddings = await self.embedding_manager.get_table_embeddings(
                table_names_to_analyze, database_type
            )

            # Prepare query embedding for reuse (avoid redundant API call in analyzer)
            precomputed_query_emb: Optional[np.ndarray] = None
            if query_embedding.size > 0:
                precomputed_query_emb = query_embedding

            # Batch score all tables (uses precomputed embeddings — zero additional API calls)
            scored_tables = await self.analyzer.score_relevance_batch(
                query,
                table_dicts,
                use_semantic=True,
                precomputed_query_embedding=precomputed_query_emb,
                precomputed_element_embeddings=precomputed_element_embeddings
                if precomputed_element_embeddings
                else None,
            )

            for table_dict, score in scored_tables:
                if score > 0.1:  # Minimum threshold
                    table_name = table_dict["name"]
                    table_scores[table_name] = max(table_scores.get(table_name, 0), score)

        # Separate exact matches (score >= 1.0) to ensure they come first
        exact_matches = [(name, score) for name, score in table_scores.items() if score >= 1.0]
        other_matches = [(name, score) for name, score in table_scores.items() if score < 1.0]

        exact_matches.sort(key=lambda x: x[1], reverse=True)
        other_matches.sort(key=lambda x: x[1], reverse=True)

        # Combine: exact matches first, then others
        sorted_tables = exact_matches + other_matches

        relevant_tables = []
        for table_name, score in sorted_tables:
            if score >= RELEVANCE_THRESHOLD and len(relevant_tables) < max_tables:
                relevant_tables.append((table_name, score))

        # Store in memory cache (always enabled, for repeated queries in same session)
        self._table_relevance_cache[mem_cache_key] = relevant_tables

        if self.cache_enabled and self.cache:
            await self.cache.set(cache_key, relevant_tables)

        return relevant_tables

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
            await self.refresh_schema()

    def _load_refresh_state_early(self) -> None:
        """Load refresh state early in initialization if index exists."""
        if self._refresh_state_file.exists():
            self._last_refresh = self._load_refresh_state()

    def _load_refresh_state(self) -> Optional[datetime]:
        """Load last refresh time from metadata file."""
        return _read_last_refresh(self._refresh_state_file)

    def _save_refresh_state(self) -> None:
        """Save refresh state to metadata file."""
        if self._last_refresh is None:
            return
        _write_last_refresh(self._refresh_state_file, self._last_refresh, self.refresh_interval)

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
