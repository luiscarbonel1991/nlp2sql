"""Embedding manager for schema vectorization and search."""

import asyncio
import hashlib
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import faiss
import numpy as np

from ..core.entities import DatabaseType
from ..exceptions import SchemaException
from ..ports.cache import CachePort
from ..ports.embedding_provider import EmbeddingProviderPort
from ..utils.cache_files import keep_as_json, read_json, read_old_metadata, to_json
from ..utils.logger import get_logger
from ..utils.storage import (
    EMBEDDINGS_LOCATION,
    STALE_TEMPORARY_SECONDS,
    SaveInProgressError,
    get_data_directory,
    index_directory_name,
    replace_files,
    temporary_file,
)

logger = get_logger(__name__)

_INDEX_FILE = "schema_index.faiss"
_METADATA_FILE = "schema_metadata.json"
# The metadata of 0.2.6 and earlier: read once, and replaced by the file above
_OLD_METADATA_FILE = "schema_metadata.pkl"
# What is kept of it. Its TF-IDF is fitted again, as at every load
_METADATA_KEYS = (
    "id_to_schema",
    "schema_to_id",
    "next_id",
    "saved_at",
    "provider_type",
    "embedding_dimension",
    "vectors_fingerprint",
)
# Written next to the index without filters by SchemaManager: the last refresh of the tables
_REFRESH_STATE_FILE = "refresh_state.json"
# Vectors hashed in the fingerprint saved with the metadata (see _vectors_fingerprint())
_FINGERPRINT_ROWS = 256
# Vectors added to a new index at a time, so a sync holds about one more copy of them
_BUILD_CHUNK_ROWS = 4096
# Saves of one directory write the same temporary files: one save at a time in a process
# (between processes, the second save of a directory gets a SaveInProgressError)
_SAVE_LOCK = threading.Lock()


def _table_of(element: dict[str, Any]) -> str | None:
    """The table a schema element belongs to: itself for a table, its table for a column."""
    if element.get("type") == "table":
        return element.get("name")
    if element.get("type") == "column":
        return element.get("table_name")
    return None


def _tables_digest(tables: Collection[str]) -> str:
    """A short digest of a set of table names, the same whatever their order."""
    return hashlib.md5("\n".join(sorted(tables)).encode(), usedforsecurity=False).hexdigest()[:12]


def _vectors_fingerprint(index: Any) -> str:  # noqa: ANN401 - a faiss index
    """The number of vectors of ``index`` and a digest of up to 256 of them, evenly spaced.

    Saved with the metadata. At load, a fingerprint that is not the one of the index file
    next to it says the two files were not saved together: another process saved between
    the two, or a crash came between their replacements.
    """
    total = index.ntotal
    digest = hashlib.sha256()
    if total:
        rows = sorted({int(row) for row in np.linspace(0, total - 1, num=min(total, _FINGERPRINT_ROWS))})
        for row in rows:
            digest.update(index.reconstruct(row).tobytes())
    return f"{total}:{digest.hexdigest()}"


def _pair_problem(index: Any, metadata: dict[str, Any]) -> str | None:  # noqa: ANN401 - a faiss index
    """Why an index file and a metadata file were not saved together, or None when they were.

    Metadata saved before 0.2.6 has no fingerprint: only the number of its elements is checked.
    """
    id_to_schema = metadata["id_to_schema"]
    total = index.ntotal
    if len(id_to_schema) != total or any(idx not in id_to_schema for idx in range(total)):
        return f"{total} vectors for {len(id_to_schema)} elements"
    fingerprint = metadata.get("vectors_fingerprint")
    if fingerprint is not None and fingerprint != _vectors_fingerprint(index):
        return "the vectors are not the ones the metadata was saved with"
    return None


def _fit_tfidf(texts: list[str]) -> tuple[Any, Any]:
    """A TF-IDF vectorizer fitted on ``texts``, and their matrix."""
    # scikit-learn takes about a second to import: load it only when indexing
    from sklearn.feature_extraction.text import TfidfVectorizer

    vectorizer = TfidfVectorizer(
        analyzer="word",
        ngram_range=(1, 2),  # Use unigrams and bigrams
        min_df=1,  # Include terms that appear even once
        stop_words="english",
    )
    return vectorizer, vectorizer.fit_transform(texts)


@dataclass
class _IndexState:
    """An index and what goes with it: what the metadata file holds, and the TF-IDF of its texts."""

    index: Any
    id_to_schema: dict[int, dict[str, Any]]
    schema_to_id: dict[str, int]
    next_id: int
    tfidf_vectorizer: Any
    tfidf_matrix: Any
    tfidf_texts: list[str]


@dataclass
class _SyncPlan:
    """What a sync builds: the elements wanted, and where each vector comes from."""

    # The key, the element and the description of each element, in the order of the index
    wanted: list[tuple[str, dict[str, Any], str]]
    database_type: DatabaseType
    # The index and metadata the vectors of known descriptions are read from
    old_index: Any
    old_info: dict[int, dict[str, Any]]
    # The id in old_index of each description it holds
    stored: dict[str, int]
    # The descriptions encoded for this sync, and their vectors, row by row
    missing: list[str]
    vectors: np.ndarray | None


class SchemaEmbeddingManager:
    """Manages embeddings for schema elements with FAISS indexing."""

    def __init__(
        self,
        database_url: str,
        embedding_provider: Optional[EmbeddingProviderPort] = None,
        embedding_model: str = "all-MiniLM-L6-v2",
        cache: Optional[CachePort] = None,
        index_path: Optional[Path] = None,
        schema_name: str = "public",
        *,
        schema_filters: dict[str, Any] | None = None,
    ):
        """
        Initialize schema embedding manager.

        Args:
            database_url: Database connection URL
            embedding_provider: Optional embedding provider. If None, embedding-based search is disabled.
            embedding_model: Model name for local adapter (unused, kept for API compatibility).
            cache: Optional cache port for caching results
            index_path: Optional custom path for index storage
            schema_name: Database schema name (default: "public"). Used to isolate embeddings per schema.
            schema_filters: The schema filters of the tables this index holds. Filters other
                than the defaults get an index of their own (see index_directory_name());
                without them, or with only the defaults, the index is the one 0.2.4 used.

        Note:
            If embedding_provider is None, the manager will work but search_similar() will
            always return empty results. This allows the system to function without embeddings
            (using text-based matching only in SchemaAnalyzer).
        """
        self.embedding_provider = embedding_provider
        self.schema_name = schema_name

        if embedding_provider is None:
            logger.info(
                "SchemaEmbeddingManager initialized without embedding provider. "
                "Embedding-based search will be disabled."
            )

        self.cache = cache

        # Create a unique directory for each database+schema combination, and for each set
        # of schema filters: an index built with other filters holds other tables
        # This prevents embeddings from different schemas being mixed together
        db_hash = index_directory_name(database_url, schema_name, schema_filters)

        # Get embeddings directory with fallback chain for containerized environments
        embeddings_dir = get_data_directory(*EMBEDDINGS_LOCATION)
        self.index_path = (index_path or embeddings_dir) / db_hash

        try:
            self.index_path.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.error("Failed to create embeddings directory", path=str(self.index_path), error=str(e))
            raise

        self.index = None
        self.id_to_schema = {}
        self.schema_to_id = {}
        self._next_id = 0

        # Hybrid Search (TF-IDF)
        self.tfidf_vectorizer = None
        self.tfidf_matrix = None
        self.tfidf_texts = []

        if embedding_provider is None:
            self.embedding_dim = None
            return

        self.embedding_dim = self.embedding_provider.get_embedding_dimension()

        self._initialize_index()

    def _initialize_index(self) -> None:
        """Load the FAISS index and its metadata, or start an empty index.

        Files that cannot be read, or that were not saved together (see _pair_problem()),
        are read a second time, in case another process was replacing them. When they still
        cannot be used, the index starts empty, with a warning, and the next
        sync_schema_elements() builds it again. The temporary files of a save that a crash
        left are deleted first.

        The metadata file of 0.2.6 and earlier is there at the first start after an upgrade,
        or after a downgrade and an upgrade. It is written again as JSON, and nothing is
        embedded.
        """
        self._remove_stale_temporary_files()
        index_file = self.index_path / _INDEX_FILE
        # The old one first: a process that replaces it deletes it once the new one is there
        metadata_files = ((_OLD_METADATA_FILE, read_old_metadata), (_METADATA_FILE, read_json))

        problem = None
        for _ in range(2):
            problem = None
            for name, read in metadata_files:
                metadata_file = self.index_path / name
                if not (index_file.exists() and metadata_file.exists()):
                    continue
                try:
                    index = faiss.read_index(str(index_file))
                    metadata = read(metadata_file)
                    problem = _pair_problem(index, metadata)
                except Exception as e:
                    problem = f"cannot be read: {e}"
                if problem is None:
                    if name == _OLD_METADATA_FILE:
                        self._load_old(index, metadata)
                    else:
                        self._load(index, metadata)
                    return
            if problem is None:
                break

        if problem is not None:
            logger.warning(
                "Schema index files not used: they are built again at the next sync",
                path=str(self.index_path),
                problem=problem,
            )
        self.index = faiss.IndexFlatIP(self.embedding_dim)  # Inner product for cosine similarity
        logger.info(
            "Created new embedding index",
            dimension=self.embedding_dim,
            provider=self.embedding_provider.provider_type,
        )

    def _load_old(self, index: Any, metadata: dict[str, Any]) -> None:  # noqa: ANN401 - a faiss index
        """Use an index whose metadata 0.2.6 or earlier wrote, and write that metadata as JSON."""
        kept = {key: metadata[key] for key in _METADATA_KEYS if key in metadata}
        files = [self.index_path / name for name in (_OLD_METADATA_FILE, _METADATA_FILE, _INDEX_FILE)]
        with _SAVE_LOCK:
            kept, as_text = keep_as_json(kept, *files)
        # An element that held an object (a repository of your own may give one) has lost it.
        # Without its TF-IDF, the next sync builds the index again from the tables, and
        # embeds nothing
        self._load(index, kept, fit_tfidf=not as_text)

    def _load(self, index: Any, metadata: dict[str, Any], *, fit_tfidf: bool = True) -> None:  # noqa: ANN401 - a faiss index
        """Use an index and its metadata read from disk, with dimension validation."""
        self.index = index
        self.id_to_schema = metadata["id_to_schema"]
        self.schema_to_id = metadata["schema_to_id"]
        self._next_id = metadata["next_id"]

        if fit_tfidf:
            try:
                self.tfidf_texts = [self.id_to_schema[idx]["description"] for idx in range(index.ntotal)]
                self.tfidf_vectorizer, self.tfidf_matrix = _fit_tfidf(self.tfidf_texts)
            except Exception as e:
                logger.warning("TF-IDF of the schema index not built: the next sync builds it", error=str(e))

        # Check dimension mismatch
        existing_dim = self.index.d
        stored_provider = metadata.get("provider_type", "unknown")
        provider_dimension = self.embedding_provider.get_embedding_dimension()

        # Compare with current provider dimension, not stored dimension
        if existing_dim != provider_dimension:
            logger.error(
                "Embedding dimension mismatch detected",
                existing_dim=existing_dim,
                provider_dimension=provider_dimension,
                stored_provider=stored_provider,
                current_provider=self.embedding_provider.provider_type,
            )
            error_msg = (
                f"Embedding provider changed. Existing index dimensions ({existing_dim}) "
                f"don't match new provider ({provider_dimension}). "
                f"Please clear the index or migrate to the new provider. "
                f"Previous provider: {stored_provider}, "
                f"Current provider: {self.embedding_provider.provider_type}. "
                f"Run: nlp2sql cache clear --embeddings"
            )
            raise SchemaException(error_msg)

        # Warn if provider type changed but dimensions match (unlikely but possible)
        if stored_provider != "unknown" and stored_provider != self.embedding_provider.provider_type:
            logger.warning(
                "Embedding provider type changed but dimensions match",
                previous_provider=stored_provider,
                current_provider=self.embedding_provider.provider_type,
                dimension=self.embedding_dim,
            )

        logger.info(
            "Loaded existing embedding index",
            elements=len(self.id_to_schema),
            dimension=self.embedding_dim,
            provider=self.embedding_provider.provider_type,
        )

    def _remove_stale_temporary_files(self) -> None:
        """Delete the temporary files that a save interrupted by a crash left (see replace_files()).

        A temporary file written in the last few minutes is left alone: it may be the save
        of another process sharing the directory.
        """
        for name in (_INDEX_FILE, _METADATA_FILE, _OLD_METADATA_FILE, _REFRESH_STATE_FILE):
            temporary = temporary_file(self.index_path / name)
            try:
                if time.time() - temporary.stat().st_mtime > STALE_TEMPORARY_SECONDS:
                    temporary.unlink()
                    logger.info("Removed a file left by an interrupted save of the schema index", path=str(temporary))
            except OSError:
                pass  # none there, or removed by another process

    async def add_schema_elements(self, elements: List[Dict[str, Any]], database_type: DatabaseType) -> None:
        """Add schema elements to the embedding index."""
        if self.embedding_provider is None or self.index is None:
            logger.debug("Skipping schema element indexing - no embedding provider")
            return

        # Phase 1: Collect elements without storing mappings yet
        # This prevents orphan mappings if embedding validation fails
        new_elements = []
        descriptions = []
        element_keys = []  # Track keys for later mapping storage

        for element in elements:
            element_key = self._create_element_key(element, database_type)

            if element_key not in self.schema_to_id:
                description = self._create_element_description(element)

                # Skip elements with empty or invalid descriptions
                is_invalid = not description or not isinstance(description, str) or not description.strip()
                if is_invalid:
                    logger.warning(
                        "Skipping element with invalid description",
                        element_key=element_key,
                        description=description,
                    )
                    continue

                descriptions.append(description)
                new_elements.append(element)
                element_keys.append(element_key)  # Store key for later

        if not new_elements or not descriptions:
            return

        # Phase 2: Generate embeddings and validate BEFORE storing any mappings
        embeddings = await self.embedding_provider.encode(descriptions)

        # Validate embeddings - if validation fails, no mappings were stored (no orphans)
        if embeddings.size == 0:
            logger.warning(
                "No embeddings generated, skipping index update",
                elements_count=len(new_elements),
                descriptions_count=len(descriptions),
            )
            return

        if len(embeddings) != len(new_elements):
            logger.error(
                "Mismatch between embeddings and elements",
                embeddings_count=len(embeddings),
                elements_count=len(new_elements),
            )
            return

        # Phase 3: Store mappings ONLY after embeddings are validated
        # This ensures mappings and FAISS index stay in sync
        for element, element_key, description in zip(new_elements, element_keys, descriptions):
            self.id_to_schema[self._next_id] = {
                "element": element,
                "database_type": database_type.value,
                "key": element_key,
                "description": description,
                "indexed_at": datetime.now().isoformat(),
            }
            self.schema_to_id[element_key] = self._next_id
            self._next_id += 1

        # Phase 4: Add to FAISS index (mappings already stored)
        self.index.add(np.array(embeddings, dtype=np.float32))

        self._update_tfidf_index(descriptions)
        await self._save_index()

        logger.info(
            "Added schema elements to index", new_elements=len(new_elements), total_elements=len(self.id_to_schema)
        )

    async def sync_schema_elements(self, elements: list[dict[str, Any]], database_type: DatabaseType) -> None:
        """Make the index hold ``elements``, in their order, as a first build of them would.

        The index is built again in the order of ``elements``. An element whose description
        (the text that is embedded) the index already holds keeps its vector, read back from
        the index; the others are encoded in one encode() call. So a table added or changed
        since the last sync costs its own texts, and a dropped table costs nothing. When the
        index already holds ``elements`` (their keys and descriptions, in that order, and
        their TF-IDF), nothing is encoded or written.

        The index is left as it is, with a warning, when ``elements`` is empty, when its
        directory is not writable or has too little free space for the save (checked before
        anything is encoded), and when the provider returns no vectors or another number of
        them. An error of the provider is raised, with the index left as it was. The new index
        is built and saved in a thread, then takes the place of the old one; when it cannot be
        saved, it is still used, with a warning, and the next start embeds the change again.
        When another process is saving the directory at the same time, this one does not
        save (see replace_files()).
        """
        if self.embedding_provider is None or self.index is None:
            return

        wanted = self._wanted_elements(elements, database_type)
        if not wanted:
            if self.index.ntotal:
                logger.warning("No schema elements to index: the schema index is left as it is")
            return
        if self._holds(wanted):
            logger.debug("Schema index is up to date", elements=len(wanted))
            return

        # The vector depends on the description only: one stored under another key (say
        # another database type) or at another place is reused as well
        stored: dict[str, int] = {}
        for idx in range(self.index.ntotal):
            stored.setdefault(self.id_to_schema[idx]["description"], idx)
        missing = list(dict.fromkeys(description for _, _, description in wanted if description not in stored))

        if not self._can_save(len(wanted), len(missing)):
            return

        vectors = None
        if missing:
            vectors = await self.embedding_provider.encode(missing)
            if vectors.size == 0 or len(vectors) != len(missing):
                logger.warning(
                    "No vectors, or not one per text, from the embedding provider: the schema index is not updated",
                    texts=len(missing),
                    vectors=len(vectors),
                )
                return

        plan = _SyncPlan(wanted, database_type, self.index, self.id_to_schema, stored, missing, vectors)
        state, save_error = await asyncio.to_thread(self._build_and_save, plan)
        removed = len(self.schema_to_id.keys() - state.schema_to_id.keys())
        self.index, self.id_to_schema, self.schema_to_id, self._next_id = (
            state.index,
            state.id_to_schema,
            state.schema_to_id,
            state.next_id,
        )
        self.tfidf_vectorizer, self.tfidf_matrix, self.tfidf_texts = (
            state.tfidf_vectorizer,
            state.tfidf_matrix,
            state.tfidf_texts,
        )
        if save_error is not None:
            self._log_save_error(save_error)
        logger.info(
            "Schema index updated",
            elements=len(wanted),
            embedded=len(missing),
            removed=removed,
        )

    def _log_save_error(self, error: Exception) -> None:
        """Say why the index a sync built is used without being saved."""
        if isinstance(error, SaveInProgressError):
            logger.info(
                "Schema index not saved: another process is saving it, or stopped while saving it "
                "in the last ten minutes. This process uses the new index",
                path=str(self.index_path),
            )
            return
        logger.warning(
            "Schema index could not be saved: this process uses the new index, "
            "and the next start embeds the change again",
            path=str(self.index_path),
            error=str(error),
        )

    def _wanted_elements(
        self, elements: list[dict[str, Any]], database_type: DatabaseType
    ) -> list[tuple[str, dict[str, Any], str]]:
        """The key, the element and the description of each of ``elements`` that can be embedded."""
        wanted = []
        for element in elements:
            description = self._create_element_description(element)
            if not description or not isinstance(description, str) or not description.strip():
                logger.warning("Skipping element with invalid description", element=element.get("name"))
                continue
            wanted.append((self._create_element_key(element, database_type), element, description))
        return wanted

    def _holds(self, wanted: list[tuple[str, dict[str, Any], str]]) -> bool:
        """Whether the index is the one a sync of ``wanted`` builds: the same elements, in order, with TF-IDF."""
        total = self.index.ntotal
        if total != len(wanted) or len(self.id_to_schema) != total:
            return False
        # An index older than TF-IDF has none: it is built again, with nothing to embed
        if self.tfidf_vectorizer is None or self.tfidf_matrix is None or self.tfidf_matrix.shape[0] != total:
            return False
        if self.tfidf_texts != [description for _, _, description in wanted]:
            return False
        for idx, (key, _, description) in enumerate(wanted):
            info = self.id_to_schema.get(idx)
            if info is None or info.get("key") != key or info.get("description") != description:
                return False
        return True

    def _can_save(self, elements: int, texts: int) -> bool:
        """Whether an index of ``elements`` can be saved: its directory is writable, with room for it.

        When it cannot, a warning says so, with the number of ``texts`` that are then not embedded.
        """
        if not self._directory_is_writable():
            logger.warning(
                "Schema index directory is not writable: the index is not updated, and the tables "
                "it holds no vector for are matched by their text",
                path=str(self.index_path),
                texts_not_embedded=texts,
            )
            return False
        free, needed = self._free_space(), self._space_to_save(elements)
        if free is not None and free < needed:
            logger.warning(
                "Too little free space to save the schema index: the index is not updated, and the "
                "tables it holds no vector for are matched by their text",
                path=str(self.index_path),
                free_bytes=free,
                needed_bytes=needed,
                texts_not_embedded=texts,
            )
            return False
        return True

    def _directory_is_writable(self) -> bool:
        """Whether a file can be created in the index directory (one is, and deleted at once)."""
        try:
            with tempfile.TemporaryFile(dir=self.index_path):
                pass
        except OSError:
            return False
        return True

    def _free_space(self) -> int | None:
        """The free space of the index directory's disk, in bytes, or None when it cannot be read."""
        try:
            return shutil.disk_usage(self.index_path).free
        except OSError:
            return None

    def _space_to_save(self, elements: int) -> int:
        """About the disk space a save of an index of ``elements`` needs, in bytes.

        Its temporary files are written whole before the old files are replaced: the vectors,
        4 bytes per dimension, and a metadata file taken to be the size of the current one.
        """
        try:
            metadata = (self.index_path / _METADATA_FILE).stat().st_size
        except OSError:
            metadata = 0
        return elements * self.embedding_dim * 4 + metadata

    def _build_and_save(self, plan: _SyncPlan) -> tuple[_IndexState, Exception | None]:
        """Build the index of ``plan.wanted`` and save it, without changing this manager.

        Runs in a thread. Returns the new index, and the error that stopped its save, if any.
        """
        position = {description: row for row, description in enumerate(plan.missing)}
        now = datetime.now().isoformat()
        index = faiss.IndexFlatIP(self.embedding_dim)
        id_to_schema: dict[int, dict[str, Any]] = {}
        schema_to_id: dict[str, int] = {}
        chunk: list[np.ndarray] = []
        for idx, (key, element, description) in enumerate(plan.wanted):
            if description in position:
                chunk.append(np.asarray(plan.vectors[position[description]], dtype=np.float32))
                indexed_at = now
            else:
                old_idx = plan.stored[description]
                chunk.append(plan.old_index.reconstruct(old_idx))
                indexed_at = plan.old_info[old_idx].get("indexed_at", now)
            id_to_schema[idx] = {
                "element": element,
                "database_type": plan.database_type.value,
                "key": key,
                "description": description,
                "indexed_at": indexed_at,
            }
            schema_to_id[key] = idx
            if len(chunk) == _BUILD_CHUNK_ROWS:
                index.add(np.vstack(chunk))
                chunk = []
        if chunk:
            index.add(np.vstack(chunk))

        texts = [description for _, _, description in plan.wanted]
        tfidf_vectorizer, tfidf_matrix = _fit_tfidf(texts)
        state = _IndexState(index, id_to_schema, schema_to_id, len(texts), tfidf_vectorizer, tfidf_matrix, texts)
        try:
            self._write_index_files(state)
        except Exception as e:
            return state, e
        return state, None

    async def search_similar(
        self,
        query: str,
        top_k: int = 10,
        database_type: Optional[DatabaseType] = None,
        min_score: float = 0.3,
        *,
        only_tables: Collection[str] | None = None,
    ) -> List[Tuple[Dict[str, Any], float]]:
        """Search for similar schema elements.

        With ``only_tables``, only the tables named there and their columns are found (see
        _search_similar_core()).
        """
        results, _ = await self._search_similar_core(query, top_k, database_type, min_score, only_tables=only_tables)
        return results

    async def search_similar_with_embedding(
        self,
        query: str,
        top_k: int = 10,
        database_type: Optional[DatabaseType] = None,
        min_score: float = 0.3,
        *,
        only_tables: Collection[str] | None = None,
    ) -> Tuple[List[Tuple[Dict[str, Any], float]], np.ndarray]:
        """Search for similar schema elements and return the query embedding.

        Same as search_similar() but also returns the query embedding so callers
        can reuse it downstream without redundant API calls.

        Returns:
            Tuple of (results, query_embedding). query_embedding is np.array([])
            when no provider, empty index, or cached result.
        """
        return await self._search_similar_core(query, top_k, database_type, min_score, only_tables=only_tables)

    async def _search_similar_core(
        self,
        query: str,
        top_k: int = 10,
        database_type: Optional[DatabaseType] = None,
        min_score: float = 0.3,
        *,
        only_tables: Collection[str] | None = None,
    ) -> Tuple[List[Tuple[Dict[str, Any], float]], np.ndarray]:
        """Core search logic returning both results and query embedding.

        With ``only_tables``, an element is a candidate only when it is one of those tables
        or a column of one: an index built for more tables (with other schema filters, or
        none) then finds what an index of those tables alone would. The other elements do
        not take the candidates' places: the index is searched again, deeper, until it gives
        as many candidates as it gives without ``only_tables``, or has none left. That costs
        no request to the embedding provider.

        Returns:
            Tuple of (results, query_embedding). query_embedding is np.array([])
            when no provider, empty index, or cached result.
        """
        empty_embedding = np.array([])

        if self.embedding_provider is None or self.index is None:
            return [], empty_embedding

        if self.index.ntotal == 0:
            return [], empty_embedding

        cache_key = f"schema_search:{query}:{top_k}:{database_type}"
        if only_tables is not None:
            cache_key += f":{_tables_digest(only_tables)}"
        if self.cache:
            cached_result = await self.cache.get(cache_key)
            if cached_result:
                return cached_result, empty_embedding

        query_embedding = await self.embedding_provider.encode([query])

        def is_candidate(idx: int) -> bool:
            if only_tables is None:
                return True
            schema_info = self.id_to_schema.get(idx)
            return schema_info is not None and _table_of(schema_info["element"]) in only_tables

        # Search in FAISS (Dense Search)
        # Get more candidates for re-ranking
        wanted = min(top_k * 3, self.index.ntotal)

        # Prepare results map for merging
        # Map: index -> {element, dense_score, sparse_score}
        candidates = {}

        # Process Dense Results
        for idx, score in self._dense_candidates(query_embedding, wanted, is_candidate):
            candidates[idx] = {"score": score, "dense_score": score, "sparse_score": 0.0}

        # Sparse Search (TF-IDF)
        for idx, score in self._sparse_candidates(query, wanted, is_candidate):
            if idx in candidates:
                candidates[idx]["sparse_score"] = score
            else:
                # If not in dense results, add it
                # Note: Dense score is 0 here, which is a penalty
                candidates[idx] = {"score": 0.0, "dense_score": 0.0, "sparse_score": score}

        # Combine Scores (Hybrid Reranking)
        # Weight: 0.5 Dense + 0.5 Sparse
        # Balanced weighting gives equal priority to semantic meaning and exact keyword matches
        # This helps ensure tables with exact name matches (like "organization" for "count organizations")
        # are properly ranked even when dense embeddings favor other tables
        alpha = 0.5
        final_results = []

        for idx, data in candidates.items():
            schema_info = self.id_to_schema[idx]

            if database_type and schema_info["database_type"] != database_type.value:
                continue

            hybrid_score = (data["dense_score"] * alpha) + (data["sparse_score"] * (1 - alpha))

            if hybrid_score < min_score:
                continue

            final_results.append((schema_info["element"], hybrid_score))

        final_results.sort(key=lambda x: x[1], reverse=True)
        results = final_results[:top_k]

        if self.cache:
            await self.cache.set(cache_key, results)

        return results, query_embedding

    def _dense_candidates(
        self, query_embedding: np.ndarray, wanted: int, is_candidate: Callable[[int], bool]
    ) -> list[tuple[int, float]]:
        """The ``wanted`` nearest elements that are candidates, nearest first, with their scores.

        When elements that are not candidates are among the nearest, the index is searched
        again for twice as many, until enough candidates are found or none is left.
        """
        query = query_embedding.astype(np.float32)
        total = self.index.ntotal
        k = wanted
        while True:
            scores, indices = self.index.search(query, k)
            found = [
                (int(idx), float(score))
                for idx, score in zip(indices[0], scores[0])
                if idx >= 0 and is_candidate(int(idx))
            ]
            if len(found) >= wanted or k >= total:
                return found[:wanted]
            k = min(k * 2, total)

    def _sparse_candidates(
        self, query: str, wanted: int, is_candidate: Callable[[int], bool]
    ) -> list[tuple[int, float]]:
        """The ``wanted`` candidates with the best TF-IDF score above 0, best first, with their scores."""
        if not self.tfidf_vectorizer or self.tfidf_matrix is None:
            return []
        try:
            query_vec = self.tfidf_vectorizer.transform([query])
            # Calculate cosine similarity between query and all docs
            from sklearn.metrics.pairwise import cosine_similarity  # deferred, see _update_tfidf

            sparse_scores = cosine_similarity(query_vec, self.tfidf_matrix).flatten()
        except Exception as e:
            logger.warning("TF-IDF search failed, falling back to dense only", error=str(e))
            return []

        # We look at all docs because sparse search is fast
        found: list[tuple[int, float]] = []
        for sparse_idx in sparse_scores.argsort()[::-1]:
            score = float(sparse_scores[sparse_idx])
            if len(found) >= wanted or score <= 0:
                break
            if is_candidate(int(sparse_idx)):
                found.append((int(sparse_idx), score))
        return found

    async def get_table_embeddings(
        self, table_names: List[str], database_type: DatabaseType, *, encode_missing: bool = True
    ) -> Dict[str, np.ndarray]:
        """Get embeddings for specific tables.

        A table the index holds no vector for is embedded with the provider, one call per
        table; with ``encode_missing`` false it is left out of the result instead.
        """
        if self.embedding_provider is None or self.index is None:
            return {}

        embeddings = {}

        for table_name in table_names:
            element_key = f"{database_type.value}:table:{table_name}"

            if element_key in self.schema_to_id:
                idx = self.schema_to_id[element_key]
                # Reconstruct embedding from index
                embedding = self.index.reconstruct(idx)
                embeddings[table_name] = embedding
            elif encode_missing:
                # Create new embedding using provider
                description = f"Table {table_name}"
                embedding_array = await self.embedding_provider.encode([description])
                embeddings[table_name] = embedding_array[0]

        return embeddings

    async def find_related_tables(
        self,
        table_name: str,
        database_type: DatabaseType,
        top_k: int = 5,
        *,
        only_tables: Collection[str] | None = None,
    ) -> List[Tuple[str, float]]:
        """Find tables related to a given table, among ``only_tables`` when given."""
        # Search using table name as query
        results = await self.search_similar(
            f"Table {table_name}",
            top_k=top_k * 2,  # Get more results to filter
            database_type=database_type,
            only_tables=only_tables,
        )

        # Filter to only tables (not columns) and exclude self
        related_tables = []
        for element, score in results:
            if element.get("type") == "table" and element.get("name") != table_name:
                related_tables.append((element["name"], score))

            if len(related_tables) >= top_k:
                break

        return related_tables

    async def update_embeddings(self, elements: List[Dict[str, Any]], database_type: DatabaseType) -> None:
        """Update embeddings for existing elements."""
        for element in elements:
            element_key = self._create_element_key(element, database_type)
            if element_key in self.schema_to_id:
                # Note: FAISS doesn't support removal, so we mark as outdated
                old_id = self.schema_to_id[element_key]
                self.id_to_schema[old_id]["outdated"] = True

        await self.add_schema_elements(elements, database_type)

    def _create_element_key(self, element: Dict[str, Any], database_type: DatabaseType) -> str:
        """Create unique key for schema element."""
        element_type = element.get("type", "unknown")
        element_name = element.get("name", "unnamed")

        if element_type == "column":
            table_name = element.get("table_name", "unknown_table")
            return f"{database_type.value}:{element_type}:{table_name}.{element_name}"
        return f"{database_type.value}:{element_type}:{element_name}"

    def _create_element_description(self, element: Dict[str, Any]) -> str:
        """Create description for embedding."""
        parts = []

        element_type = element.get("type", "unknown")
        element_name = element.get("name", "unnamed")

        parts.append(f"{element_type.capitalize()} {element_name}")

        if "description" in element:
            parts.append(element["description"])

        if element_type == "table" and "columns" in element:
            col_names = [col.get("name", "") for col in element["columns"][:10]]
            if col_names:
                parts.append(f"Columns: {', '.join(col_names)}")

        if element_type == "column" and "data_type" in element:
            parts.append(f"Type: {element['data_type']}")
            if "table_name" in element:
                parts.append(f"In table: {element['table_name']}")

        if element.get("foreign_keys"):
            fk_tables = [fk.get("ref_table", "") for fk in element["foreign_keys"]]
            if fk_tables:
                # Sorted: the order of a set changes with the hash seed of each process, and
                # the text embedded for the table would change with it
                parts.append(f"Related to: {', '.join(sorted(set(fk_tables)))}")

        return " | ".join(parts)

    async def _save_index(self) -> None:
        """Save FAISS index and metadata (see _write_index_files()). An empty index is not saved.

        When another process is saving the directory at the same time, this one does not.
        """
        if self.index is None or self.index.ntotal == 0:
            return
        try:
            self._write_index_files(
                _IndexState(
                    self.index,
                    self.id_to_schema,
                    self.schema_to_id,
                    self._next_id,
                    self.tfidf_vectorizer,
                    self.tfidf_matrix,
                    self.tfidf_texts,
                )
            )
        except SaveInProgressError:
            logger.info("Schema index not saved: another process is saving it", path=str(self.index_path))

    def _write_index_files(self, state: _IndexState) -> None:
        """Write the metadata file, which holds the index's fingerprint, then the index file.

        Neither file is ever half written (see replace_files()). The metadata file is
        replaced first: a crash before the index file is replaced leaves the new metadata
        next to the old vectors, which its fingerprint tells apart at load. A process that
        reads the files between the two replacements reads them again. The metadata file of
        an older version is deleted before the index file is replaced: that version, or this
        one, would take it with the vectors of other elements (before 0.2.6 it has no
        fingerprint, and only the count is compared). The record of the last refresh of the
        tables is in a file of its own since 0.2.6, so nothing else writes the metadata file.
        """
        metadata = {
            "id_to_schema": state.id_to_schema,
            "schema_to_id": state.schema_to_id,
            "next_id": state.next_id,
            "saved_at": datetime.now().isoformat(),
            "provider_type": self.embedding_provider.provider_type,
            "embedding_dimension": self.embedding_dim,
            "vectors_fingerprint": _vectors_fingerprint(state.index),
        }
        # A repository of your own may give elements that hold objects: the search and the
        # texts embedded use them as text
        content = to_json(metadata, as_text=set())
        with _SAVE_LOCK:
            replace_files(
                [
                    (self.index_path / _METADATA_FILE, lambda f: f.write(content)),
                    (self.index_path / _OLD_METADATA_FILE, None),
                    (
                        self.index_path / _INDEX_FILE,
                        lambda f: faiss.write_index(state.index, faiss.PyCallbackIOWriter(f.write)),
                    ),
                ]
            )

    def _update_tfidf_index(self, new_texts: List[str]) -> None:
        """Update TF-IDF index with new texts."""
        self.tfidf_texts.extend(new_texts)

        # Re-fit vectorizer on all texts
        # Note: For very large schemas, this might be slow and need optimization
        # (e.g., incremental fitting or batching), but for <100k elements it's fine.
        if self.tfidf_texts:
            self.tfidf_vectorizer, self.tfidf_matrix = _fit_tfidf(self.tfidf_texts)

    async def clear_index(self) -> None:
        """Clear the embedding index."""
        self.index = faiss.IndexFlatIP(self.embedding_dim)
        self.id_to_schema = {}
        self.schema_to_id = {}
        self._next_id = 0

        self.tfidf_vectorizer = None
        self.tfidf_matrix = None
        self.tfidf_texts = []

        if self.cache:
            await self.cache.clear()

        for name in (_INDEX_FILE, _METADATA_FILE, _OLD_METADATA_FILE):
            path = self.index_path / name
            for file in (path, temporary_file(path)):
                if file.exists():
                    file.unlink()

        logger.info("Cleared embedding index")
