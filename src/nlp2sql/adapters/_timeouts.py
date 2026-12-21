"""The time limits of the built-in repositories: connecting, and reading the schema (#164).

NLP2SQL_CONNECT_TIMEOUT and NLP2SQL_SCHEMA_TIMEOUT, read when a repository is built. 0 means
that nlp2sql sets no limit, and passes none to the driver.
"""

from __future__ import annotations

import os
from typing import Any

from ..config.settings import settings
from ..core.statement_timeout import check_timeout_seconds

# PostgreSQL's statement_timeout is a 32-bit number of milliseconds, about 24.8 days
_POSTGRES_MAX_MILLISECONDS = 2_147_483_647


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


def libpq_schema_timeout_statement(timeout_seconds: int) -> str:
    """``SET LOCAL statement_timeout = <ms>`` for ``timeout_seconds``, or "" for 0.

    SET LOCAL ends with the transaction, whether it is rolled back or committed, so a
    connection that a pool keeps does not carry it to its next user.
    """
    if not timeout_seconds:
        return ""
    return f"SET LOCAL statement_timeout = {min(timeout_seconds * 1000, _POSTGRES_MAX_MILLISECONDS)}"
