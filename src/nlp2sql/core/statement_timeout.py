"""The errors of a query that ran into a time limit, and the time limits of the schema reads.

execute_query() has a statement timeout of timeout_seconds. Reading the schema has
NLP2SQL_SCHEMA_TIMEOUT, and every connection NLP2SQL_CONNECT_TIMEOUT (#164).
"""

from __future__ import annotations

import numbers
import re

# The key of ExecutionErrorInfo.metadata where QueryGenerationService says how many earlier
# timeouts of the same question it sent to repair. DefaultRepairPolicy repairs one.
TIMEOUTS_REPAIRED = "timeouts_repaired"

# PostgreSQL's query_canceled. A cancel request, such as pg_cancel_backend(), raises it too,
# and says "canceling statement due to user request"
POSTGRES_QUERY_CANCELED = "57014"
# PostgreSQL's lock_not_available: a lock_timeout stopped the statement. nlp2sql sets none
POSTGRES_LOCK_NOT_AVAILABLE = "55P03"

# NLP2SQL_CONNECT_TIMEOUT and NLP2SQL_SCHEMA_TIMEOUT, in seconds; 0 sets no limit
DEFAULT_CONNECT_TIMEOUT_SECONDS = 10
DEFAULT_SCHEMA_TIMEOUT_SECONDS = 60
# One year: the largest connect_timeout PyMySQL takes, and MariaDB's largest lock_wait_timeout
# and max_statement_time
MAX_TIMEOUT_SECONDS = 31_536_000

# What Redshift says when its statement_timeout stops a query, "Query (150) canceled on user's
# request" in AWS's documentation of statement_timeout, and when another user cancels it
_CANCELED_ON_REQUEST = re.compile(r"\bcancell?ed on user's request", re.IGNORECASE)

# Only the Python API has a way to change the limit: the timeout_seconds argument of ask(),
# generate_sql() and the repositories' execute_query(). The CLI and the MCP server use their
# default, 30 s, and the error must not send their users to an option they do not have.
HOW_TO_CHANGE_THE_LIMIT = (
    "The Python API sets the limit with timeout_seconds; the CLI and the MCP server have no option for it."
)

# How the errors below start. A repository writes them only for a query that the limit
# stopped, so what follows, the server's words, cannot make them another error: PostgreSQL
# adds a CONTEXT line when the limit stops a query inside a function, such as
# `SQL function "_pg_truetypmod" statement 1`, and the line can quote a statement
_NAMES_THE_LIMIT = re.compile(r"Query execution failed: cancelled after \S+ s \(statement timeout\): ")

# How the errors of a server that did not answer by the client's limit, a few seconds after
# its own, start when execute_query() raises them: it can initialize the repository too. The
# words hold for a server that said nothing, for one whose rows were still arriving, and for a
# statement that MySQL's max_execution_time does not stop
_SAYS_NOT_ANSWERED = re.compile(
    r"(?:Query execution|Database initialization) failed: stopped waiting after \S+ s, "
    r"because the server did not finish its answer or stop the "
)
_MAY_BE_SILENT = "The server, or a pooler or proxy in front of it, may have stopped answering"


def is_postgres_statement_timeout(
    error: BaseException,
    *,
    elapsed_seconds: float | None = None,
    timeout_seconds: float | None = None,
) -> bool:
    """Whether ``error``, raised by psycopg2, is a query cancelled at statement_timeout.

    Read from the error's SQLSTATE and its primary message, not from ``str(error)``, which
    can quote the query. PostgreSQL says "canceling statement due to statement timeout", but
    in the language of its lc_messages, and Redshift says "Query (150) canceled on user's
    request", the words of a cancel request too. So a cancel that came at or after the limit,
    ``elapsed_seconds`` after the query was sent, is the limit's: the server would have
    stopped the query at the limit before any other cancel.
    """
    message = getattr(getattr(error, "diag", None), "message_primary", None) or ""
    cancelled = getattr(error, "pgcode", None) == POSTGRES_QUERY_CANCELED
    if cancelled and "statement timeout" in message:
        return True
    if not (cancelled or _CANCELED_ON_REQUEST.search(message)):
        return False
    return elapsed_seconds is not None and timeout_seconds is not None and 0 < timeout_seconds <= elapsed_seconds


def statement_timeout_error(timeout_seconds: float, server_error: str) -> str:
    """The error of a query that the database cancelled at its statement timeout.

    It names the limit, then gives the database's own words and how to change the limit:
    ``Query execution failed: cancelled after 30 s (statement timeout): canceling statement
    due to statement timeout. The Python API sets the limit with timeout_seconds; ...``
    """
    return (
        f"Query execution failed: cancelled after {timeout_seconds} s (statement timeout): "
        f"{server_error.strip()}. {HOW_TO_CHANGE_THE_LIMIT}"
    )


def names_the_limit(message: str) -> bool:
    """Whether ``message`` is a repository's error for a query the statement timeout stopped.

    True for the errors of statement_timeout_error(), whatever the server's words in them hold.
    """
    return _NAMES_THE_LIMIT.match(message) is not None


def says_not_answered(message: str) -> bool:
    """Whether ``message`` is a repository's error for a query whose answer the client stopped waiting for."""
    return _SAYS_NOT_ANSWERED.match(message) is not None


def client_timeout_error(timeout_seconds: float, waited_seconds: float, client_error: str = "") -> str:
    """The error of a query the server neither answered nor stopped, so the client stopped waiting.

    The repositories wait a few seconds more than the statement timeout and then drop the
    connection (#189). ``client_error`` is the driver's words, when they say what happened:
    psycopg2's say that the server closed the connection.
    """
    words = f": {client_error.strip()}" if client_error else ""
    return (
        f"Query execution failed: stopped waiting after {waited_seconds} s, because the server did not finish its "
        f"answer or stop the query at the {timeout_seconds} s statement timeout{words}. {_MAY_BE_SILENT}. "
        f"{HOW_TO_CHANGE_THE_LIMIT}"
    )


def check_timeout_seconds(value: object, *, name: str) -> int:
    """``value`` as an int if it is a whole number of seconds from 0 to MAX_TIMEOUT_SECONDS.

    0 means that nlp2sql sets no limit. A whole number is any ``numbers.Integral`` but
    ``bool``, as for the row cap.

    Raises:
        TypeError: For ``bool``, ``float``, ``str`` and anything else that is not a whole number.
        ValueError: For a whole number below 0 or above MAX_TIMEOUT_SECONDS.
    """
    if isinstance(value, bool) or not isinstance(value, numbers.Integral):
        raise TypeError(
            f"{name} must be a whole number of seconds, 0 for no limit; got {value!r} ({type(value).__name__})"
        )
    seconds = int(value)
    if not 0 <= seconds <= MAX_TIMEOUT_SECONDS:
        raise ValueError(f"{name} must be from 0 to {MAX_TIMEOUT_SECONDS} seconds, 0 for no limit; got {seconds}")
    return seconds


# How the error of a schema read that NLP2SQL_SCHEMA_TIMEOUT stopped ends
_SCHEMA_TIMEOUT_ADVICE = (
    "Another session may hold a lock on a table of the schema (such as a migration or an open transaction), "
    "or the catalog is slow to read: set NLP2SQL_SCHEMA_TIMEOUT to more seconds, or to 0 for no limit."
)


def schema_timeout_error(timeout_seconds: int, server_error: str, *, waited_seconds: int | None = None) -> str:
    """The error of a schema read that NLP2SQL_SCHEMA_TIMEOUT, set by nlp2sql, stopped.

    ``reading the schema stopped after 60 s (NLP2SQL_SCHEMA_TIMEOUT): canceling statement due
    to statement timeout. Another session may hold a lock ...``. With ``waited_seconds`` a
    later limit of the server stopped the read, that long after it started.
    It does not start like the errors of execute_query()'s timeout: names_the_limit() is
    False for it, so a schema read is never repaired as a query.
    """
    if waited_seconds is None:
        stopped = f"reading the schema stopped after {timeout_seconds} s (NLP2SQL_SCHEMA_TIMEOUT)"
    else:
        stopped = (
            f"reading the schema stopped after {waited_seconds} s, because the server did not stop it "
            f"at the {timeout_seconds} s of NLP2SQL_SCHEMA_TIMEOUT"
        )
    return f"{stopped}: {server_error.strip()}. {_SCHEMA_TIMEOUT_ADVICE}"


def schema_not_answered_error(limit_seconds: float, limit: str, waited_seconds: float, client_error: str = "") -> str:
    """The error of a schema read the server neither answered nor stopped, so the client stopped waiting (#189).

    ``limit`` names the server's limit, ``limit_seconds``, which is NLP2SQL_SCHEMA_TIMEOUT or a
    statement_timeout of the user's.
    """
    words = f": {client_error.strip()}" if client_error else ""
    advice = (
        "; if the catalog is only slow to read, set NLP2SQL_SCHEMA_TIMEOUT to more seconds, or to 0 for no limit"
        if limit == "NLP2SQL_SCHEMA_TIMEOUT"
        else ""
    )
    return (
        f"stopped waiting after {waited_seconds} s, because the server did not finish its answer or stop the "
        f"statement at the {limit_seconds} s of {limit}{words}. {_MAY_BE_SILENT}{advice}."
    )


def schema_limit_error(limit: str, server_error: str) -> str:
    """The error of a schema read that a time limit nlp2sql did not set stopped.

    ``limit`` names it, as in ``reading the schema stopped at the server's lock_wait_timeout
    (not set by nlp2sql): ...``. NLP2SQL_SCHEMA_TIMEOUT is not named: changing it would not
    change that limit.
    """
    return f"reading the schema stopped at {limit} (not set by nlp2sql): {server_error.strip()}"


# The time limits of a PostgreSQL or Redshift session that nlp2sql does not set for a schema read
POSTGRES_LOCK_TIMEOUT = "a lock_timeout of the server, the database, the role or the connection"
POSTGRES_STATEMENT_TIMEOUT = "a statement_timeout of the server, the database, the role or the connection"


def postgres_schema_read_error(
    error: BaseException, *, elapsed_seconds: float | None, timeout_seconds: int
) -> str | None:
    """The message of a PostgreSQL or Redshift schema read that a time limit stopped, else None.

    ``timeout_seconds`` is the statement_timeout that nlp2sql set for the read, 0 when it set
    none. Only that limit is named as NLP2SQL_SCHEMA_TIMEOUT: a lock_timeout, which nlp2sql
    never sets, and a statement_timeout it did not set get schema_limit_error().
    """
    if timeout_seconds and is_postgres_statement_timeout(
        error, elapsed_seconds=elapsed_seconds, timeout_seconds=timeout_seconds
    ):
        return schema_timeout_error(timeout_seconds, str(error))
    if getattr(error, "pgcode", None) == POSTGRES_LOCK_NOT_AVAILABLE:
        return schema_limit_error(POSTGRES_LOCK_TIMEOUT, str(error))
    if not timeout_seconds and is_postgres_statement_timeout(error):
        return schema_limit_error(POSTGRES_STATEMENT_TIMEOUT, str(error))
    return None
