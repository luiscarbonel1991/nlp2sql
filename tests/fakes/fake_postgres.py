"""A stand-in for psycopg2.connect(): a PostgreSQL database that lives in memory.

It answers the statements PostgreSQLRepository sends: the connection test of
initialize(), the schema lookup in pg_namespace, the bulk query of get_tables(), the
session settings of execute_query(), and any other query with ``rows``, whatever LIMIT
it has. A query sent after ``SET ...;`` in the same execute, as the schema reads are, is
answered as the query. As with psycopg2, a cursor gives tuples, and one opened with a
``cursor_factory`` (RealDictCursor) gives dicts, which keep the last value of the columns
that share a name. Each table has one column, ``id``. It records the statements as
sent and their parameters, the parameters of every connection, the name of every cursor opened (None for a
client cursor) and how each query was fetched. Patch it in with
``monkeypatch.setattr(psycopg2, "connect", fake.connect)``; install() does the same in a
child process, such as the MCP server of tests/fakes/mcp_tools.py.
"""

import socket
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
    # The answer to a query the repository does not send itself. A row whose columns share a
    # name is a list of (name, value) pairs
    rows: list[dict[str, Any] | list[tuple[str, Any]]] = field(default_factory=lambda: [{"orders": 2}])
    statements: list[str] = field(default_factory=list)
    # The parameters each statement was sent with
    parameters: list[Any] = field(default_factory=list)
    connections: int = 0
    # The keyword arguments of each psycopg2.connect()
    connect_kwargs: list[dict[str, Any]] = field(default_factory=list)
    # Raised by a query that contains the key, as a server error
    errors: dict[str, BaseException] = field(default_factory=dict)
    # The name of each cursor, None for a client cursor, and each fetch: the size asked
    # of fetchmany(), or "all" for fetchall()
    cursor_names: list[str | None] = field(default_factory=list)
    fetches: list[int | str] = field(default_factory=list)
    # The client encoding of every connection, as psycopg2 spells it
    encoding: str = "UTF8"

    def connect(self, **kwargs: Any) -> "_Connection":  # noqa: ANN401 - psycopg2.connect's parameters
        self.connections += 1
        self.connect_kwargs.append(kwargs)
        return _Connection(self)

    def install(self) -> "FakePostgres":
        psycopg2.connect = self.connect
        return self

    def lookups(self) -> int:
        """How many times a schema was looked up in pg_namespace."""
        return sum(1 for statement in self.statements if "current_database(), EXISTS" in statement)

    def _answer(self, query: str, params: Any) -> list[Any]:  # noqa: ANN401 - psycopg2's parameters
        query = _after_settings(query)
        for text, error in self.errors.items():
            if text in query:
                raise error
        if "WITH table_info AS" in query:
            schema = params["schema"]
            return [_table_row(schema, name) for name in self.tables.get(schema, [])]
        if "current_database(), EXISTS" in query:
            return [(self.database, params[0] in self.tables)]
        if "FROM pg_namespace" in query:
            return [(schema,) for schema in sorted(self.tables)]
        if query.strip() == "SELECT 1":
            return [(1,)]
        if query.lstrip().upper().startswith("SET "):
            return []
        return list(self.rows)


def _after_settings(query: str) -> str:
    """``query`` without the SET statements that start it, as in ``SET LOCAL x = 1; SELECT ...``."""
    while query.lstrip().upper().startswith("SET ") and query.split(";", 1)[-1].strip() and ";" in query:
        query = query.split(";", 1)[1]
    return query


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
        self.encoding = server.encoding
        # Connected to nothing, for the client's limit to watch
        self._socket = socket.socket()

    def fileno(self) -> int:
        return self._socket.fileno()

    def cursor(self, name: str | None = None, cursor_factory: object = None) -> "_Cursor":
        self.server.cursor_names.append(name)
        return _Cursor(self.server, name, as_dicts=cursor_factory is not None)

    def set_session(self, **kwargs: Any) -> None:  # noqa: ANN401 - psycopg2's parameters
        return None

    def close(self) -> None:
        self._socket.close()


class _Cursor:
    def __init__(self, server: FakePostgres, name: str | None = None, *, as_dicts: bool = False) -> None:
        self.server = server
        self.name = name
        self.as_dicts = as_dicts
        self.rows: list[Any] = []
        self.position = 0
        self.description: list[tuple[str]] | None = None
        self._description: list[tuple[str]] | None = None

    def execute(self, query: object, params: Any = None) -> None:  # noqa: ANN401 - psycopg2's parameters
        # SET search_path comes as a psycopg2.sql.Composed, which needs a real connection to render
        text = query if isinstance(query, str) else "SET search_path"
        self.server.statements.append(text)
        self.server.parameters.append(params)
        rows = self.server._answer(text, params)
        self.position = 0
        self._description = None
        if rows and isinstance(rows[0], dict | list):
            pairs = [list(row.items()) if isinstance(row, dict) else row for row in rows]
            self._description = [(name,) for name, _ in pairs[0]]
            rows = [dict(row) if self.as_dicts else tuple(value for _, value in row) for row in pairs]
        self.rows = rows
        # A named cursor only DECLAREs the query: its description comes with the first FETCH
        self.description = None if self.name else self._description

    def fetchone(self) -> Any:  # noqa: ANN401 - a row of any shape
        return self.rows[0] if self.rows else None

    def fetchmany(self, size: int) -> list[Any]:
        self.server.fetches.append(size)
        self.description = self._description
        batch = self.rows[self.position : self.position + size]
        self.position += len(batch)
        return list(batch)

    def fetchall(self) -> list[Any]:
        self.server.fetches.append("all")
        self.description = self._description
        rest = self.rows[self.position :]
        self.position = len(self.rows)
        return list(rest)

    def close(self) -> None:
        return None
