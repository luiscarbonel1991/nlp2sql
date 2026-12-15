"""Query execution port for optional execution-time validation and repair."""

from abc import ABC, abstractmethod

from ..core.row_limit import DEFAULT_MAX_ROWS


class QueryExecutionPort(ABC):
    """Execute generated SQL in read-only mode."""

    @abstractmethod
    async def execute_readonly(
        self,
        sql: str,
        timeout_seconds: int = 30,
        limit: int | None = DEFAULT_MAX_ROWS,
    ) -> dict[str, object]:
        """Execute a read-only SQL statement and return execution metadata.

        Args:
            sql: The SQL statement to execute.
            timeout_seconds: Query timeout in seconds.
            limit: Most rows to return, 1000 by default; None returns every row. A
                repository's execute_query(limit=...) takes the same values.

        Returns:
            The dict of a repository's execute_query(): ``results``, ``columns``,
            ``row_count`` and ``execution_time_ms``, and, when the implementation knows
            them, ``truncated`` (rows past ``limit`` were left out) and ``executed_sql``
            (the SQL that ran).
        """
        pass
