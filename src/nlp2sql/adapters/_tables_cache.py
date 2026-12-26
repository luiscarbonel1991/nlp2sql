"""The table list of a schema, cached on disk: shared by the database adapters.

Reading the tables, columns and keys of a large schema takes seconds, so each adapter
keeps the result in a JSON file next to the schema index and reuses it until it is older
than NLP2SQL_SCHEMA_CACHE_TTL_HOURS. The pickle file of 0.2.6 and earlier is not read: the
tables are read from the database again, and the first save or refresh deletes it.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

from ..ports.schema_repository import TableInfo
from ..utils.cache_files import read_json, to_json
from ..utils.logger import get_logger
from ..utils.storage import EMBEDDINGS_LOCATION, get_data_directory, tables_cache_directory_name

logger = get_logger(__name__)

SCHEMA_CACHE_TTL_HOURS = int(os.getenv("NLP2SQL_SCHEMA_CACHE_TTL_HOURS", "24"))


class TablesCacheMixin:
    """Disk cache of get_tables() for a repository with a connection string and a schema.

    The adapter sets ``tables_cache_version`` and changes it whenever its queries fill
    TableInfo differently, so files written by an older release are read again from
    the database.
    """

    tables_cache_version: ClassVar[str]
    # An empty table list is neither saved nor read back: nlp2sql refuses to ask about a
    # schema with no tables, and a remembered empty list would keep refusing for the whole
    # TTL after the tables are created (or, on Redshift, after the user may see them)
    cache_empty_table_list: ClassVar[bool] = False

    connection_string: str
    schema_name: str
    _cache_dir: Path | None

    def _get_cache_dir(self) -> Path:
        """Directory of this connection's cache, created if it does not exist."""
        cache_dir = self._cache_directory()
        cache_dir.mkdir(parents=True, exist_ok=True)
        return cache_dir

    def _cache_directory(self) -> Path:
        """Directory of this connection's cache: same base as the schema index, with its /tmp fallback.

        Not created here: reading the tables of a schema that does not exist writes no cache
        (without NLP2SQL_EMBEDDINGS_DIR, get_data_directory() creates ./embeddings, or its /tmp
        fallback, if it is missing).
        """
        if self._cache_dir is None:
            base_dir = get_data_directory(*EMBEDDINGS_LOCATION)
            self._cache_dir = base_dir / tables_cache_directory_name(self.connection_string)
        return self._cache_dir

    def _get_tables_cache_path(self, schema: str) -> Path:
        return self._get_cache_dir() / f"tables_cache_{schema}.json"

    def _tables_cache_file(self, schema: str) -> Path:
        """The cache file of ``schema``, its directory not created."""
        return self._cache_directory() / f"tables_cache_{schema}.json"

    def _old_tables_cache_file(self, schema: str) -> Path:
        """The cache file of ``schema`` that 0.2.6 and earlier wrote."""
        return self._tables_cache_file(schema).with_suffix(".pkl")

    def _read_tables_cache(self, schema: str) -> dict[str, Any] | None:
        """The cache file of ``schema`` if it exists, is current and is not expired."""
        cache_path = self._tables_cache_file(schema)
        # A save here deletes the older version's file: one that is there was written later
        if not cache_path.exists() or self._old_tables_cache_file(schema).exists():
            return None

        try:
            cache_data = read_json(cache_path)
            reason = self._why_unusable(cache_data, schema)
            if reason:
                logger.debug("Tables cache not used", path=str(cache_path), reason=reason)
                return None
            return {**cache_data, "tables": [TableInfo(**table) for table in cache_data["tables"]]}
        except Exception as e:
            logger.warning("Failed to read tables cache", error=str(e))
            return None

    def _why_unusable(self, cache_data: object, schema: str) -> str | None:
        if not isinstance(cache_data, dict) or cache_data.get("version") != self.tables_cache_version:
            return "written for another cache version"
        created_at = cache_data.get("created_at")
        if not isinstance(created_at, datetime):
            return "no creation time"
        if datetime.now() - created_at > timedelta(hours=SCHEMA_CACHE_TTL_HOURS):
            return "expired"
        if cache_data.get("schema_name") != schema:
            return "written for another schema"
        if not cache_data.get("tables") and not self.cache_empty_table_list:
            # Written by 0.2.3 or earlier, which saved empty lists
            return "an empty table list"
        return None

    def _is_cache_valid(self, schema: str) -> bool:
        return self._read_tables_cache(schema) is not None

    def _load_tables_from_cache(self, schema: str) -> list[TableInfo] | None:
        cache_data = self._read_tables_cache(schema)
        if cache_data is None:
            return None

        tables = cache_data.get("tables", [])
        logger.info("Loaded tables from disk cache", count=len(tables), schema=schema)
        return tables

    def _save_tables_to_cache(self, tables: list[TableInfo], schema: str) -> None:
        if not tables and not self.cache_empty_table_list:
            logger.debug("Skipping cache save for empty tables list", schema=schema)
            return

        cache_path = self._get_tables_cache_path(schema)
        cache_data = {
            "tables": [vars(table) for table in tables],
            "created_at": datetime.now(),
            "schema_name": schema,
            "table_count": len(tables),
            "version": self.tables_cache_version,
        }
        try:
            cache_path.write_bytes(to_json(cache_data))
            self._old_tables_cache_file(schema).unlink(missing_ok=True)
        except Exception as e:
            logger.warning("Failed to save tables to cache", error=str(e))
            return
        logger.info("Tables saved to disk cache", count=len(tables), cache_path=str(cache_path))

    def clear_cache(self) -> None:
        """Delete the cached table list of every schema of this connection."""
        try:
            for pattern in ("tables_cache_*.json", "tables_cache_*.pkl"):
                for cache_file in self._get_cache_dir().glob(pattern):
                    cache_file.unlink()
                    logger.info("Cache file deleted", path=str(cache_file))
        except Exception as e:
            logger.warning("Failed to clear cache", error=str(e))

    async def refresh_schema(self) -> None:
        """Drop the cached table list so the next get_tables() reads the database again.

        Runs nothing against the database, and creates nothing.
        """
        for cache_path in (self._tables_cache_file(self.schema_name), self._old_tables_cache_file(self.schema_name)):
            try:
                cache_path.unlink()
            except FileNotFoundError:
                continue
            except OSError as e:
                logger.warning("Failed to remove tables cache", path=str(cache_path), error=str(e))
                continue
            logger.info("Schema cache invalidated", schema=self.schema_name)
