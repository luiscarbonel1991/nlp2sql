"""The error of a query that ran into the statement timeout of execute_query()."""

from __future__ import annotations

import re

# The key of ExecutionErrorInfo.metadata where QueryGenerationService says how many earlier
# timeouts of the same question it sent to repair. DefaultRepairPolicy repairs one.
TIMEOUTS_REPAIRED = "timeouts_repaired"

# PostgreSQL's query_canceled. A cancel request, such as pg_cancel_backend(), raises it too,
# and says "canceling statement due to user request"
POSTGRES_QUERY_CANCELED = "57014"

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
_NAMES_THE_LIMIT = re.compile(
    r"Query execution failed: (?:cancelled after \S+ s \(statement timeout\)"
    r"|stopped waiting after \S+ s, because the server did not stop the query at the \S+ s statement timeout): "
)


def is_postgres_statement_timeout(error: BaseException) -> bool:
    """Whether ``error``, raised by psycopg2, is a query cancelled at statement_timeout.

    Read from the error's SQLSTATE and its primary message, not from ``str(error)``, which
    can quote the query.
    """
    if getattr(error, "pgcode", None) != POSTGRES_QUERY_CANCELED:
        return False
    message = getattr(getattr(error, "diag", None), "message_primary", None) or ""
    return "statement timeout" in message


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

    True for the errors of statement_timeout_error() and client_timeout_error(), whatever the
    server's words in them hold.
    """
    return _NAMES_THE_LIMIT.match(message) is not None


def client_timeout_error(timeout_seconds: float, waited_seconds: float, client_error: str) -> str:
    """The error of a query the server did not stop at the statement timeout, so the client stopped waiting.

    MySQL's max_execution_time does not interrupt every statement, so the MySQL repository
    waits a few seconds more than the limit and then drops the connection.
    """
    return (
        f"Query execution failed: stopped waiting after {waited_seconds} s, because the server did not stop "
        f"the query at the {timeout_seconds} s statement timeout: {client_error.strip()}. {HOW_TO_CHANGE_THE_LIMIT}"
    )
