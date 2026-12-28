"""The time limits of the built-in repositories: connecting, and reading the schema (#164).

NLP2SQL_CONNECT_TIMEOUT and NLP2SQL_SCHEMA_TIMEOUT, read when a repository is built. 0 means
that nlp2sql sets no limit, and passes none to the driver.
"""

from __future__ import annotations

import os
import re
from typing import Any, NamedTuple

from ..config.settings import settings
from ..core.statement_timeout import check_timeout_seconds

# PostgreSQL's statement_timeout is a 32-bit number of milliseconds, about 24.8 days
_POSTGRES_MAX_MILLISECONDS = 2_147_483_647

# Seconds the client waits beyond the server's own limit before it gives the connection up:
# the error of a server that is alive, which says more, has time to arrive. A server may also
# be alive and not stop: MySQL's max_execution_time does not interrupt every statement
CLIENT_TIMEOUT_MARGIN_SECONDS = 5

# A statement_timeout in libpq's options, as in "-c statement_timeout=5s", its value as
# PostgreSQL reads it, and the seconds of each unit. Without one it is milliseconds
_STATEMENT_TIMEOUT_OPTION = re.compile(r"statement[_-]timeout=(\S*)", re.IGNORECASE)
_STATEMENT_TIMEOUT_VALUE = re.compile(r"(\d+(?:\.\d+)?)(us|ms|s|min|h|d)?")
_UNIT_SECONDS = {"us": 1e-6, "ms": 1e-3, "s": 1, "min": 60, "h": 3600, "d": 86400}


class SchemaLimit(NamedTuple):
    """After how many ``seconds`` the server should stop a schema read, 0 for never, and whose limit it is."""

    seconds: float
    name: str


NO_SCHEMA_LIMIT = SchemaLimit(0, "")


def connect_timeout() -> int:
    """NLP2SQL_CONNECT_TIMEOUT: seconds a connection attempt may take, 0 for none.

    Checked again here: Settings does not validate a value assigned in code, such as
    ``nlp2sql.settings.connect_timeout = "5"``.
    """
    return check_timeout_seconds(settings.connect_timeout, name="NLP2SQL_CONNECT_TIMEOUT")


def schema_timeout() -> int:
    """NLP2SQL_SCHEMA_TIMEOUT: seconds a statement that reads the schema may run, 0 for none."""
    return check_timeout_seconds(settings.schema_timeout, name="NLP2SQL_SCHEMA_TIMEOUT")


def _uses_a_service(params: dict[str, Any]) -> bool:
    """Whether libpq reads parameters from a service file, which may set the limits itself."""
    return "service" in params or bool(os.environ.get("PGSERVICE"))


def add_libpq_connect_timeout(params: dict[str, Any]) -> None:
    """Give the psycopg2 ``params`` NLP2SQL_CONNECT_TIMEOUT as connect_timeout, unless another is set.

    The URL's connect_timeout, PGCONNECT_TIMEOUT and a libpq service (``service`` in the URL,
    or PGSERVICE) come first. Without any of them libpq waits for the operating system: 75 s
    on macOS for a host that does not answer. libpq applies it to each address it tries.
    """
    seconds = connect_timeout()
    set_elsewhere = "connect_timeout" in params or os.environ.get("PGCONNECT_TIMEOUT") or _uses_a_service(params)
    if seconds and not set_elsewhere:
        params["connect_timeout"] = str(seconds)


def libpq_schema_timeout(params: dict[str, Any]) -> int:
    """The statement_timeout nlp2sql sets on a PostgreSQL or Redshift schema read, 0 for none.

    NLP2SQL_SCHEMA_TIMEOUT, unless the URL's ``options`` or PGOPTIONS already set a
    statement_timeout (written with ``_`` or ``-``): that one is the user's, and stays.
    """
    seconds = schema_timeout()
    options = f"{params.get('options', '')} {os.environ.get('PGOPTIONS', '')}".lower().replace("-", "_")
    return 0 if "statement_timeout" in options else seconds


def libpq_schema_limit(params: dict[str, Any]) -> SchemaLimit:
    """The limit after which the client of a PostgreSQL or Redshift schema read expects an answer.

    NLP2SQL_SCHEMA_TIMEOUT, or, when nlp2sql leaves the read the statement_timeout of the URL's
    ``options`` or PGOPTIONS, that one. A value that cannot be read here counts as no limit, so
    that the client never gives up a read the server would have let go on.
    """
    seconds = libpq_schema_timeout(params)
    if seconds or not schema_timeout():
        return SchemaLimit(seconds, "NLP2SQL_SCHEMA_TIMEOUT")
    # libpq reads PGOPTIONS only without options in the URL. The server keeps the last value
    values = _STATEMENT_TIMEOUT_OPTION.findall(params.get("options") or os.environ.get("PGOPTIONS", ""))
    value = _STATEMENT_TIMEOUT_VALUE.fullmatch(values[-1]) if values else None
    theirs = float(value[1]) * _UNIT_SECONDS[value[2] or "ms"] if value else 0.0
    return SchemaLimit(int(theirs) if theirs.is_integer() else theirs, "the statement_timeout in the URL or PGOPTIONS")


def client_timeout(server_seconds: float) -> float | None:
    """How long the client waits for a statement that the server stops after ``server_seconds``.

    None, no limit, when the server has none.
    """
    return server_seconds + CLIENT_TIMEOUT_MARGIN_SECONDS if server_seconds > 0 else None


def libpq_schema_timeout_statement(timeout_seconds: int) -> str:
    """``SET LOCAL statement_timeout = <ms>`` for ``timeout_seconds``, or "" for 0.

    SET LOCAL ends with the transaction, whether it is rolled back or committed, so a
    connection that a pool keeps does not carry it to its next user.
    """
    if not timeout_seconds:
        return ""
    return f"SET LOCAL statement_timeout = {min(timeout_seconds * 1000, _POSTGRES_MAX_MILLISECONDS)}"
