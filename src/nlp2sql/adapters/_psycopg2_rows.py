"""Check and read a query on a psycopg2 connection: at most the row cap, plus one row (#160).

Shared by the PostgreSQL and Redshift repositories.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from psycopg2.extensions import encodings

from ..core.result_columns import unique_column_names
from ..core.row_limit import cut_rows
from ..core.sql_safety import is_safe_query
from ..exceptions import SecurityException
from ..utils.logger import get_logger
from ._client_limit import no_limit

if TYPE_CHECKING:
    from psycopg2.extensions import connection, cursor

logger = get_logger(__name__)

# The name of the server-side cursor; each connection opens one
CURSOR_NAME = "nlp2sql_rows"
# PostgreSQL reads the count of FETCH FORWARD n as a 32-bit integer: 2147483648 is a syntax error
POSTGRES_MAX_FETCH = 2_147_483_647


def check_as_sent(conn: connection, sql: str) -> None:
    """Check ``sql`` again when the encoding of ``conn`` sends a character as another one of ASCII.

    EUC_JP and SHIFT_JIS_2004 do so with a yen sign. The encoding can come from the URL, the
    environment, the role or the database, so only the open connection knows it; psycopg2
    keeps it, so nothing is asked of the server.

    Raises:
        SecurityException: If the text that the server gets contains prohibited operations
    """
    codec = None if sql.isascii() else encodings.get(conn.encoding)
    if codec is None:
        return
    sent = "".join(ch if ch.isascii() else _as_sent(ch, codec) for ch in sql)
    if sent == sql:
        return
    is_safe, error_message = is_safe_query(sent)
    if not is_safe:
        logger.warning("Unsafe query rejected", sql=sql[:100], reason=error_message)
        raise SecurityException(f"Query rejected: {error_message}")


def _as_sent(ch: str, codec: str) -> str:
    # "?" for a character that the encoding does not have: psycopg2 refuses to send it
    sent = ch.encode(codec, "replace")
    return sent.decode("ascii") if sent.isascii() else ch


def read_rows(  # noqa: PLR0913 - max_fetch and restart_limit have defaults
    conn: connection,
    sql: str,
    cap: int | None,
    *,
    server_side: bool,
    max_fetch: int = POSTGRES_MAX_FETCH,
    restart_limit: Callable[[], None] = no_limit,
) -> tuple[list[dict[str, Any]], list[str], bool]:
    """The rows of ``sql`` as dicts, their keys, and whether rows past ``cap`` were left.

    The keys are the names of the columns, in order, with a number added to a name that
    repeats (unique_column_names()). The rows are read as tuples, because psycopg2's
    RealDictCursor keeps only the last value of the columns that share a name.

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
        restart_limit: Starts the client's limit again. The caller starts it for the query, and
            each FETCH is another statement.
    """
    if cap is None:
        everything = conn.cursor()
        everything.execute(sql)
        rows = everything.fetchall()
        columns = _columns(everything)
        return [dict(zip(columns, row, strict=True)) for row in rows], columns, False

    # A named cursor is not closed: CLOSE would be one more statement, and the caller closes
    # the connection
    reader = conn.cursor(name=CURSOR_NAME) if server_side else conn.cursor()
    reader.execute(sql)
    wanted = cap + 1
    rows = []
    while len(rows) < wanted:
        size = min(wanted - len(rows), max_fetch)
        if server_side:
            restart_limit()
        batch = reader.fetchmany(size)
        rows.extend(batch)
        if len(batch) < size:
            break
    kept, truncated = cut_rows(rows, cap)
    # A named cursor has its description only after the first fetch
    columns = _columns(reader)
    return [dict(zip(columns, row, strict=True)) for row in kept], columns, truncated


def _columns(reader: cursor) -> list[str]:
    return unique_column_names([column[0] for column in reader.description or ()])
