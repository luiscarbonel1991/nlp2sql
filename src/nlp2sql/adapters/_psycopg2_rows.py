"""Read at most the row cap of a query, plus one row, on a psycopg2 connection (#160).

Shared by the PostgreSQL and Redshift repositories.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from psycopg2.extras import RealDictCursor

from ..core.row_limit import cut_rows

if TYPE_CHECKING:
    from psycopg2.extensions import connection, cursor

# The name of the server-side cursor; each connection opens one
CURSOR_NAME = "nlp2sql_rows"
# PostgreSQL reads the count of FETCH FORWARD n as a 32-bit integer: 2147483648 is a syntax error
POSTGRES_MAX_FETCH = 2_147_483_647


def read_rows(
    conn: connection,
    sql: str,
    cap: int | None,
    *,
    server_side: bool,
    max_fetch: int = POSTGRES_MAX_FETCH,
) -> tuple[list[dict[str, Any]], list[str], bool]:
    """The rows of ``sql`` as dicts, its column names, and whether rows past ``cap`` were left.

    With ``cap`` None every row is read on a client cursor, as before #160. Otherwise at
    most ``cap + 1`` rows are fetched and ``cap`` are returned. Without ``server_side``
    that is a client cursor, which receives the whole result before the cut: the
    caller uses it when the SQL ends in LIMIT cap + 1, or in a LIMIT of its own of at
    most ``cap`` rows, for EXPLAIN, and on Redshift. With ``server_side`` the query runs
    as a named cursor (DECLARE ... CURSOR, then FETCH), which leaves the rest of the
    result unread: the caller closes the connection, which ends the transaction and the
    cursor. PostgreSQL never plans a DECLAREd query in parallel, so the caller uses it
    only for SQL with neither of those LIMITs.

    No arguments go with the SQL, so a % in it stays SQL.

    Args:
        conn: A connection in a transaction, as psycopg2 opens one: a named cursor needs it.
        sql: The query to run.
        cap: Most rows to return, or None for every row.
        server_side: Whether to run the query as a named cursor.
        max_fetch: Most rows asked for in one fetch.
    """
    if cap is None:
        everything = conn.cursor(cursor_factory=RealDictCursor)
        everything.execute(sql)
        rows = everything.fetchall()
        return [dict(row) for row in rows], _columns(everything), False

    if server_side:
        # Not closed: CLOSE would be one more statement, and the caller closes the connection
        reader = conn.cursor(name=CURSOR_NAME, cursor_factory=RealDictCursor)
    else:
        reader = conn.cursor(cursor_factory=RealDictCursor)
    reader.execute(sql)
    wanted = cap + 1
    rows = []
    while len(rows) < wanted:
        size = min(wanted - len(rows), max_fetch)
        batch = reader.fetchmany(size)
        rows.extend(batch)
        if len(batch) < size:
            break
    kept, truncated = cut_rows(rows, cap)
    # A named cursor has its description only after the first fetch
    return [dict(row) for row in kept], _columns(reader), truncated


def _columns(reader: cursor) -> list[str]:
    return [column[0] for column in reader.description] if reader.description else []
