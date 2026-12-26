"""Schema Repository Port - Interface for database schema management."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from ..core.row_limit import DEFAULT_MAX_ROWS


@dataclass
class TableInfo:
    """Information about a database table."""

    name: str
    schema: str
    columns: List[Dict[str, Any]]
    primary_keys: List[str]
    foreign_keys: List[Dict[str, Any]]
    indexes: List[Dict[str, Any]]
    row_count: Optional[int] = None
    size_bytes: Optional[int] = None
    description: Optional[str] = None
    last_updated: Optional[datetime] = None


@dataclass
class SchemaMetadata:
    """Metadata about the database schema."""

    database_name: str
    database_type: str  # postgres, mysql, etc.
    version: str
    total_tables: int
    total_size_bytes: Optional[int] = None
    last_analyzed: Optional[datetime] = None
    custom_metadata: Optional[Dict[str, Any]] = None


class SchemaRepositoryPort(ABC):
    """Abstract interface for schema repository."""

    @abstractmethod
    async def get_tables(self, schema_name: Optional[str] = None) -> List[TableInfo]:
        """Get all tables in the database or specific schema."""
        pass

    @abstractmethod
    async def get_table_info(self, table_name: str, schema_name: Optional[str] = None) -> TableInfo:
        """Get detailed information about a specific table."""
        pass

    @abstractmethod
    async def search_tables(self, pattern: str) -> List[TableInfo]:
        """Search tables by name pattern."""
        pass

    @abstractmethod
    async def get_related_tables(self, table_name: str) -> List[TableInfo]:
        """Get tables related through foreign keys."""
        pass

    @abstractmethod
    async def get_schema_metadata(self) -> SchemaMetadata:
        """Get metadata about the entire schema."""
        pass

    @abstractmethod
    async def refresh_schema(self) -> None:
        """Refresh schema information from database."""
        pass

    @abstractmethod
    async def get_table_sample_data(self, table_name: str, limit: int = 5) -> List[Dict[str, Any]]:
        """Get sample data from a table."""
        pass

    @abstractmethod
    async def execute_query(
        self,
        sql: str,
        limit: int | None = DEFAULT_MAX_ROWS,
        timeout_seconds: int = 30,
    ) -> Dict[str, Any]:
        """Execute a read-only SQL query and return results.

        Args:
            sql: The SQL query to execute (must be SELECT/WITH/EXPLAIN)
            limit: Most rows to return, 1000 by default: the first ``limit`` rows of the
                result, which the built-in repositories cut while reading. None returns
                every row and runs the SQL unchanged.
            timeout_seconds: Query timeout in seconds (default: 30)

        Returns:
            Dictionary with:
                - results: List of row dictionaries
                - columns: List of column names: the keys of each row, in order. The
                  built-in repositories add a number to a name that repeats (count,
                  count_2), so every column has its own key
                - row_count: Number of rows returned
                - execution_time_ms: Query execution time
            The built-in repositories also return:
                - truncated: True when the query had more than ``limit`` rows, which
                  were not returned
                - row_limit: The limit the query ran with, None for none
                - executed_sql: The SQL sent to the database, which can end in a
                  LIMIT added to stop the database early

        Raises:
            TypeError: If limit is not a whole number or None (built-in repositories)
            ValueError: If limit is below 1 (built-in repositories)
            SecurityException: If query contains prohibited operations
            SchemaException: If query execution fails; with the built-in repositories,
                ``details["executed_sql"]`` is the SQL that ran
        """
        pass

    def clear_cache(self) -> None:
        """Clear any cached data.

        Optional implementation. Adapters can override this method to clear
        their local caches (e.g., tables cache stored on disk).

        This is a synchronous method since cache clearing is typically a
        simple file operation that doesn't require async I/O.
        """
        pass  # Default no-op, adapters can override
