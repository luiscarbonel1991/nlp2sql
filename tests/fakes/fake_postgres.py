"""A stand-in for psycopg2.connect(): a PostgreSQL database that lives in memory.

It answers the statements PostgreSQLRepository sends: the connection test of
initialize(), the schema lookup in pg_namespace, the bulk query of get_tables(), the
session settings of execute_query(), and any other query with ``rows``. Each table has
one column, ``id``. Patch it in with ``monkeypatch.setattr(psycopg2, "connect",
fake.connect)``; install() does the same in a child process, such as the MCP server of
tests/fakes/mcp_tools.py.
"""

from dataclasses import dataclass, field
from typing import Any

import psycopg2


@dataclass
class FakePostgres:
    """Database ``database``, whose user schemas are the keys of ``tables``.

    The default is a database whose only user schema is ``sales``: ``public`` was removed.
    """

    database: str = "shop"
    tables: dict[str, list[str]] = field(default_factory=lambda: {"sales": ["orders"]})
    # The answer to a query the repository does not send itself
    rows: list[dict[str, Any]] = field(default_factory=lambda: [{"orders": 2}])
    statements: list[str] = field(default_factory=list)
    connections: int = 0

    def connect(self, **kwargs: Any) -> "_Connection":  # noqa: ANN401 - psycopg2.connect's parameters
        self.connections += 1
        return _Connection(self)

    def install(self) -> "FakePostgres":
        psycopg2.connect = self.connect
        return self

    def lookups(self) -> int:
        """How many times a schema was looked up in pg_namespace."""
        return sum(1 for statement in self.statements if "current_database()" in statement)

    def _answer(self, query: str, params: Any) -> list[Any]:  # noqa: ANN401 - psycopg2's parameters
        if "WITH table_info AS" in query:
            schema = params["schema"]
            return [_table_row(schema, name) for name in self.tables.get(schema, [])]
        if "current_database()" in query:
            return [(self.database, params[0] in self.tables)]
        if "FROM pg_namespace" in query:
            return [(schema,) for schema in sorted(self.tables)]
        if query.strip() == "SELECT 1":
            return [(1,)]
        if query.lstrip().upper().startswith("SET "):
            return []
        return [dict(row) for row in self.rows]


def _table_row(schema: str, name: str) -> dict[str, Any]:
    return {
        "table_name": name,
        "table_schema": schema,
        "table_comment": None,
        "size_bytes": 8192,
        "row_count": 2,
        "column_name": "id",
        "data_type": "integer",
        "is_nullable": "NO",
        "column_default": None,
        "character_maximum_length": None,
        "numeric_precision": 32,
        "numeric_scale": None,
        "column_comment": None,
        "ordinal_position": 1,
        "pk_columns": ["id"],
        "fk_column": None,
        "ref_table": None,
        "ref_column": None,
        "fk_constraint": None,
    }


class _Connection:
    def __init__(self, server: FakePostgres) -> None:
        self.server = server

    def cursor(self, cursor_factory: object = None) -> "_Cursor":
        return _Cursor(self.server)

    def set_session(self, **kwargs: Any) -> None:  # noqa: ANN401 - psycopg2's parameters
        return None

    def close(self) -> None:
        return None


class _Cursor:
    def __init__(self, server: FakePostgres) -> None:
        self.server = server
        self.rows: list[Any] = []
        self.description: list[tuple[str]] | None = None

    def execute(self, query: object, params: Any = None) -> None:  # noqa: ANN401 - psycopg2's parameters
        # SET search_path comes as a psycopg2.sql.Composed, which needs a real connection to render
        text = query if isinstance(query, str) else "SET search_path"
        self.server.statements.append(text)
        self.rows = self.server._answer(text, params)
        first = self.rows[0] if self.rows else None
        self.description = [(name,) for name in first] if isinstance(first, dict) else None

    def fetchone(self) -> Any:  # noqa: ANN401 - a row of any shape
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[Any]:
        return list(self.rows)

    def close(self) -> None:
        return None
