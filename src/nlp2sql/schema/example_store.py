"""Example store for managing and retrieving query examples using vector similarity."""

from __future__ import annotations

import hashlib
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import faiss
import numpy as np

from ..exceptions import SchemaException
from ..ports.embedding_provider import EmbeddingProviderPort
from ..ports.example_repository import ExampleRepositoryPort
from ..utils.cache_files import as_saved
from ..utils.logger import get_logger
from ..utils.storage import EXAMPLES_LOCATION, get_data_directory, index_directory_name
from ._index_files import IndexFiles, StoredIndex

logger = get_logger(__name__)

_INDEX_FILE = "examples_index.faiss"
_METADATA_FILE = "examples_metadata.json"
# The metadata of 0.2.6 and earlier: read once, and replaced by the file above
_OLD_METADATA_FILE = "examples_metadata.pkl"
# Vectors hashed in the fingerprint saved with the metadata: each one, up to this many. The
# files of two saves may differ in one example, whose SQL would answer another question
_FINGERPRINT_ROWS = 10_000
# One save of examples at a time in a process (see IndexFiles)
_SAVE_LOCK = threading.Lock()


def _example_as_saved(example: dict[str, Any], as_text: set[str]) -> dict[str, Any]:
    """``example`` as the next start reads it (see as_saved()), with each value of its metadata apart."""
    # A release candidate of 0.2.0 may have saved an example without metadata
    return as_saved({**example, "metadata": as_saved(example.get("metadata") or {}, as_text)}, as_text)


class ExampleStore(ExampleRepositoryPort):
    """FAISS-based implementation of ExampleRepositoryPort.

    Uses FAISS vector indexing for semantic similarity search of few-shot
    examples. Supports per-database isolation when ``database_url`` is
    provided, preventing example contamination across different database
    connections.
    """

    def __init__(
        self,
        embedding_provider: EmbeddingProviderPort,
        index_path: Path | None = None,
        database_url: str | None = None,
        schema_name: str = "public",
    ):
        """
        Initialize example store.

        Args:
            embedding_provider: Embedding provider for vectorizing questions.
            index_path: Optional custom path for index storage. Takes precedence
                over automatic directory resolution.
            database_url: Optional database URL for per-database isolation.
                When provided, examples are stored in a subdirectory hashed from
                ``database_url:schema_name``, preventing collisions across databases.
                When omitted, a single global directory is used (backward compatible).
            schema_name: Database schema name (default: ``"public"``). Used together
                with *database_url* for index isolation.
        """
        self.embedding_provider = embedding_provider
        self.embedding_dim = self.embedding_provider.get_embedding_dimension()

        # Resolve writable base directory with fallback chain
        self.index_path = index_path or get_data_directory(*EXAMPLES_LOCATION)
        if index_path is None and database_url:
            # Per-database isolation (same pattern as SchemaEmbeddingManager); without a
            # database, the global directory (backward compatible)
            self.index_path /= index_directory_name(database_url, schema_name)

        try:
            self.index_path.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.error("Failed to create examples directory", path=str(self.index_path), error=str(e))
            raise

        # FAISS index for similarity search
        self.index = None
        self.id_to_example = {}
        self.example_to_id = {}
        self._next_id = 0

        # Initialize or load index
        self._initialize_index()

    @property
    def _files(self) -> IndexFiles:
        return IndexFiles(
            directory=self.index_path,
            index_name=_INDEX_FILE,
            metadata_name=_METADATA_FILE,
            old_metadata_name=_OLD_METADATA_FILE,
            entries_key="id_to_example",
            entry_name="question and SQL",
            fingerprint_rows=_FINGERPRINT_ROWS,
            save_lock=_SAVE_LOCK,
        )

    def _initialize_index(self) -> None:
        """Load the FAISS index and its metadata, with dimension validation, or start an empty index.

        When the files are damaged, or were not saved together (see IndexFiles.read()), the
        store starts empty, with a warning: only its owner has the examples to add again, so
        the first save keeps those files under other names. Files that cannot be opened now
        are an error, and stay. The temporary files of a save that a crash left are deleted first.
        """
        self._files.remove_stale_temporary_files()
        stored, problem = self._files.read()
        if stored is None:
            if problem is not None:
                logger.warning(
                    "Example index files not used: the store starts empty. connect(examples=[...]) and "
                    "nlp2sql query --examples-file add the examples they are given, and an ExampleStore of your own "
                    "stays empty until you add its examples again: embedding them is paid with OpenAI embeddings. "
                    "The first save keeps these files next to the new ones, adding .damaged to their names",
                    path=str(self.index_path),
                    problem=problem,
                )
            self.index = faiss.IndexFlatIP(self.embedding_dim)
            logger.info("Created new example index", dimension=self.embedding_dim)
            return

        metadata = self._keep_old_metadata(stored) if stored.old else stored.metadata
        self.index = stored.index
        self.id_to_example = metadata["id_to_example"]
        self.example_to_id = metadata["example_to_id"]
        self._next_id = metadata["next_id"]

        # Dimension validation (same pattern as SchemaEmbeddingManager)
        existing_dim = self.index.d
        provider_dim = self.embedding_provider.get_embedding_dimension()
        if existing_dim != provider_dim:
            stored_provider = metadata.get("provider_type", "unknown")
            raise SchemaException(
                f"Example store embedding dimension mismatch. "
                f"Index has {existing_dim} dims but provider produces {provider_dim}. "
                f"Previous provider: {stored_provider}, "
                f"current provider: {self.embedding_provider.provider_type}. "
                f"Clear with: nlp2sql cache clear --embeddings"
            )

        logger.info(
            "Loaded existing example index",
            examples=len(self.id_to_example),
            dimension=self.embedding_dim,
        )

    def _keep_old_metadata(self, stored: StoredIndex) -> dict[str, Any]:
        """Write the metadata of 0.2.6 or earlier again as JSON. Nothing is embedded."""
        not_read: set[str] = set()
        for entry in stored.metadata["id_to_example"].values():
            entry["example"] = _example_as_saved(entry["example"], not_read)
        metadata, _ = self._files.keep_old(stored.index, stored.metadata)
        if not_read:
            logger.warning(
                "Values of the examples, such as dates in their metadata, are not read from the file of an older "
                "version: they are now empty, and come back when the examples are given again, with "
                "connect(examples=[...]), nlp2sql query --examples-file or add_examples(). Nothing is embedded for it",
                path=str(self.index_path),
            )
        return metadata

    async def add_examples(self, examples: list[dict[str, Any]]) -> None:
        """
        Add examples to the store.

        An example whose question and SQL are stored is not embedded again: when the rest of
        it differs, it replaces the stored copy, which keeps its vector.

        Args:
            examples: List of examples with format:
                {"question": str, "sql": str, "database_type": str, "metadata": dict}
        """
        new_examples: dict[str, dict[str, Any]] = {}
        as_text: set[str] = set()
        replaced = 0
        given: set[str] = set()

        for example in examples:
            # Create unique key based on question and SQL
            example_key = self._create_example_key(example)
            if example_key in given:
                continue
            given.add(example_key)
            enriched_example = _example_as_saved(self._enrich_example(example), as_text)

            if example_key in self.example_to_id:
                # Saved also when it is a copy that was replaced before: a change that is taken back
                # must reach the files. So two processes that give different copies each write
                # them once per start, with nothing embedded
                stored = self.id_to_example[self.example_to_id[example_key]]
                if stored["example"] != enriched_example:
                    stored["example"] = enriched_example
                    replaced += 1
            else:
                new_examples[example_key] = enriched_example

        added: list[tuple[int, str, dict[str, Any]]] = []
        if new_examples:
            # Create embeddings for rich example descriptions
            texts = [self._create_example_embedding_text(example) for example in new_examples.values()]
            embeddings = np.asarray(await self.embedding_provider.encode(texts), dtype=np.float32)
            if len(embeddings) != len(texts):
                raise ValueError(f"The embedding provider returned {len(embeddings)} vectors for {len(texts)} examples")

            # Registered only now, with their vectors: when the call above fails, a retry adds
            # them. Another call may have added some of them meanwhile
            added = [
                (row, key, example)
                for row, (key, example) in enumerate(new_examples.items())
                if key not in self.example_to_id
            ]
            self.index.add(embeddings[[row for row, _, _ in added]])
            for _, key, example in added:
                self.id_to_example[self._next_id] = {
                    "example": example,
                    "key": key,
                    "indexed_at": datetime.now().isoformat(),
                }
                self.example_to_id[key] = self._next_id
                self._next_id += 1

        if added or replaced:
            if as_text:
                logger.warning(
                    "Values of the examples are kept as text, because their types cannot be saved: empty text for one "
                    "that contains itself or is nested too deeply",
                    types=sorted(as_text),
                )

            # Save index
            await self._save_index()

            logger.info(
                "Added examples to index",
                new_examples=len(added),
                replaced_examples=replaced,
                total_examples=len(self.id_to_example),
            )

    async def search_similar(
        self,
        question: str,
        top_k: int = 5,
        database_type: str | None = None,
        min_score: float = 0.3,
    ) -> list[dict[str, Any]]:
        """
        Search for similar examples.

        Args:
            question: User's question
            top_k: Number of examples to return
            database_type: Optional filter by database type, as text or as a DatabaseType
            min_score: Minimum similarity score

        Returns:
            List of examples sorted by relevance
        """
        database_type = getattr(database_type, "value", database_type)
        if self.index.ntotal == 0:
            return []

        # Create query embedding
        query_embedding = await self.embedding_provider.encode([question])

        # Search in FAISS
        k = min(top_k * 2, self.index.ntotal)
        scores, indices = self.index.search(query_embedding.astype(np.float32), k)

        # Filter and format results
        results = []
        for idx, score in zip(indices[0], scores[0]):
            if idx < 0:
                continue

            example_info = self.id_to_example[idx]
            example = example_info["example"]

            # Filter by database type if specified
            if database_type and example.get("database_type") != database_type:
                continue

            # Filter by minimum score
            if score < min_score:
                continue

            results.append({**example, "similarity_score": float(score)})

            if len(results) >= top_k:
                break

        return results

    def _create_example_key(self, example: dict[str, Any]) -> str:
        """Create unique key for example."""
        # Use hash of question + SQL to avoid duplicates
        content = f"{example['question']}|{example['sql']}"
        return hashlib.md5(content.encode()).hexdigest()

    def _enrich_example(self, example: dict[str, Any]) -> dict[str, Any]:
        """Normalize metadata so downstream selectors can rely on it."""
        metadata = dict(example.get("metadata", {}))
        metadata.setdefault("tables", self._extract_sql_tables(example.get("sql", "")))
        return {**example, "metadata": metadata}

    def _create_example_embedding_text(self, example: dict[str, Any]) -> str:
        """Create richer text used to index examples semantically."""
        metadata = example.get("metadata", {})
        tables = metadata.get("tables", [])
        metrics = metadata.get("metrics", [])
        dimensions = metadata.get("dimensions", [])
        intent = metadata.get("intent")

        parts = [f"Question: {example['question']}", f"SQL: {example['sql']}"]
        if tables:
            parts.append(f"Tables: {', '.join(tables)}")
        if metrics:
            parts.append(f"Metrics: {', '.join(metrics)}")
        if dimensions:
            parts.append(f"Dimensions: {', '.join(dimensions)}")
        if intent:
            parts.append(f"Intent: {intent}")

        return " | ".join(parts)

    def _extract_sql_tables(self, sql: str) -> list[str]:
        matches = re.findall(r"\b(?:from|join)\s+([a-zA-Z0-9_.\"]+)", sql, flags=re.IGNORECASE)
        tables: list[str] = []
        for match in matches:
            table_name = match.strip('"').split(".")[-1]
            if table_name not in tables:
                tables.append(table_name)
        return tables

    async def _save_index(self) -> None:
        """Save the FAISS index and its metadata, with the provider they come from (see IndexFiles.write()).

        A save that fails, or that another process blocks, leaves the files that are there,
        and this store goes on with its examples.
        """
        metadata = {
            "id_to_example": self.id_to_example,
            "example_to_id": self.example_to_id,
            "next_id": self._next_id,
            "saved_at": datetime.now().isoformat(),
            "provider_type": self.embedding_provider.provider_type,
            "embedding_dimension": self.embedding_dim,
        }
        try:
            self._files.write(self.index, metadata, keep_damaged=True)
        except Exception as e:
            logger.warning(
                "Examples not saved: this process uses them, and the next start embeds again those it is given "
                "that are not on disk",
                path=str(self.index_path),
                error=str(e),
            )

    async def clear(self) -> None:
        """Clear the example store."""
        self.index = faiss.IndexFlatIP(self.embedding_dim)
        self.id_to_example = {}
        self.example_to_id = {}
        self._next_id = 0

        # Remove saved files
        self._files.delete()

        logger.info("Cleared example store")

    def get_stats(self) -> dict[str, Any]:
        """Get statistics about the example store."""
        return {
            "total_examples": len(self.id_to_example),
            "embedding_dimension": self.embedding_dim,
            "provider_type": self.embedding_provider.provider_type,
        }
