"""MySQL and MariaDB repository for schema management.

Uses PyMySQL (sync, pure Python) inside asyncio.to_thread(), with a new connection per
call, like the PostgreSQL repository. PyMySQL is an optional dependency: install it with
``pip install 'nlp2sql[mysql]'``.

In MySQL a schema and a database are the same thing. The schema this repository reads is
the database of the URL; a ``schema_name`` other than the default ``"public"`` names
another database of the same server.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, unquote, urlsplit

from ..core.result_columns import unique_column_names
from ..core.row_limit import check_max_rows, cut_rows
from ..core.sql_safety import DEFAULT_QUERY_ROWS, apply_row_limit, is_safe_query
from ..core.statement_timeout import (
    client_timeout_error,
    schema_limit_error,
    schema_not_answered_error,
    schema_timeout_error,
    statement_timeout_error,
)
from ..exceptions import ConfigurationException, SchemaException, SchemaNotFoundException, SecurityException
from ..ports.schema_repository import SchemaMetadata, SchemaRepositoryPort, TableInfo
from ..utils.logger import get_logger
from ..utils.redaction import UNREADABLE_URL
from ._tables_cache import TablesCacheMixin
from ._timeouts import CLIENT_TIMEOUT_MARGIN_SECONDS, connect_timeout, schema_timeout

if TYPE_CHECKING:
    from pymysql.connections import Connection

logger = get_logger(__name__)

SCHEMA_CACHE_VERSION = "1.1"  # Change when the queries fill TableInfo differently. 1.1: ref_schema

DEFAULT_PORT = 3306
# What connect(), the CLI and the MCP server pass when the caller names no schema
DEFAULT_SCHEMA_NAME = "public"
DIALECT = "mysql"

# Above this many names, the keys and columns of the whole schema are read and filtered
# here instead of sending the names in an IN (...) list
MAX_NAMES_IN_QUERY = 100

# What the server answers a connection to a database it does not have. A user without
# privileges on a database of that name gets 1044 instead, so that a database it may not
# use does not show whether it exists.
UNKNOWN_DATABASE = 1049  # ER_BAD_DB_ERROR
DATABASE_ACCESS_DENIED = 1044  # ER_DBACCESS_DENIED_ERROR
# The statement timeout stopped the query: max_execution_time on MySQL, max_statement_time
# on MariaDB
STATEMENT_TIMEOUT_ERRORS = frozenset({3024, 1969})  # ER_QUERY_TIMEOUT, ER_STATEMENT_TIMEOUT
# PyMySQL's error when the connection breaks or, with READ_TIMED_OUT, when read_timeout passed
SERVER_LOST = 2013  # CR_SERVER_LOST
# Python's words for read_timeout, without and with TLS (#189). A connection that the system
# gave up says "[Errno 110] Connection timed out" there
READ_TIMED_OUT = re.compile(r"\((?:The read operation )?timed out\)", re.IGNORECASE)
# lock_wait_timeout stopped a statement that waited for a metadata lock, such as a schema read
# behind ALTER TABLE
LOCK_WAIT_TIMEOUT = 1205  # ER_LOCK_WAIT_TIMEOUT
# The limits that stop a schema read, named in its error when nlp2sql did not set them (#164)
SERVER_LIMITS = {
    LOCK_WAIT_TIMEOUT: "the server's lock_wait_timeout",
    3024: "the server's max_execution_time",
    1969: "the server's max_statement_time",
}
# MySQL's largest max_execution_time, in milliseconds, and the largest lock_wait_timeout of
# both servers, in seconds
MAX_EXECUTION_TIME_MS = 4_294_967_295
MAX_LOCK_WAIT_TIMEOUT = 31_536_000
# Connection character sets in which a yen sign is the byte of a backslash
YEN_IS_A_BACKSLASH = frozenset({"sjis", "ujis"})
# The server's own databases, not offered when a schema name is wrong
SYSTEM_DATABASES = frozenset({"information_schema", "mysql", "performance_schema", "sys"})


def _flag(value: str) -> bool:
    lowered = value.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ValueError(value)


# URL query parameters handed to PyMySQL, by its own names. Anything else is refused:
# local_infile lets the server ask for files of this machine, init_command runs SQL on
# connect, read_default_file reads a local file, and client_flag can allow several
# statements per query.
URL_PARAMETERS: dict[str, Callable[[str], Any]] = {
    "charset": str,
    "connect_timeout": int,
    "read_timeout": int,
    "write_timeout": int,
    "ssl_ca": str,
    "ssl_cert": str,
    "ssl_key": str,
    "ssl_key_password": str,
    "ssl_disabled": _flag,
    "ssl_verify_cert": _flag,
    "ssl_verify_identity": _flag,
    "unix_socket": str,
}


def _load_driver() -> ModuleType:
    try:
        import pymysql  # optional dependency, imported when a repository is built
    except ImportError as error:
        raise ImportError("MySQL and MariaDB need the PyMySQL driver: pip install 'nlp2sql[mysql]'") from error
    return pymysql


def parse_mysql_url(url: str) -> dict[str, Any]:
    """PyMySQL connection arguments for a ``mysql://``, ``mysql+pymysql://`` or ``mariadb://`` URL.

    Raises ConfigurationException for a URL that cannot be read or that carries a query
    parameter outside URL_PARAMETERS. The message never repeats the URL or a value.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        # "from None": the ValueError repeats the bad port, which can be a piece of the password
        raise ConfigurationException(UNREADABLE_URL.format(database="MySQL")) from None

    params: dict[str, Any] = {
        "host": parts.hostname or "localhost",
        "port": port or DEFAULT_PORT,
        "user": unquote(parts.username or ""),
        "password": unquote(parts.password or ""),
        "database": unquote(parts.path.lstrip("/")),
        "charset": "utf8mb4",
    }
    for name, value in parse_qsl(parts.query, keep_blank_values=True):
        convert = URL_PARAMETERS.get(name)
        if convert is None:
            raise ConfigurationException(
                f"MySQL URL parameter '{name}' is not supported. Supported: {', '.join(sorted(URL_PARAMETERS))}"
            )
        try:
            params[name] = convert(value)
        except ValueError as error:
            raise ConfigurationException(f"MySQL URL parameter '{name}' has a value that cannot be read") from error
    return params


def _schema_of(schema_name: str | None, url_database: str) -> str:
    """The database that ``schema_name`` names: the URL's for the default, "public"."""
    return url_database if schema_name in (None, "", DEFAULT_SCHEMA_NAME) else schema_name


def cached_schema_names(database_url: str, schema_name: str) -> list[str]:
    """The names under which the caches of one database are kept on disk, for ``nlp2sql cache``.

    The first is the database's own, which names its table list. The schema and example
    indexes are named after the schema the caller of connect() gave, so those of the URL's
    database can be under its name, under the default, "public", or under "". A URL that no
    repository accepts has no caches: ``schema_name`` is returned as it is. Does not need
    PyMySQL.
    """
    try:
        url_database = parse_mysql_url(database_url)["database"]
    except ConfigurationException:
        return [schema_name]
    database = _schema_of(schema_name, url_database)
    if not database:
        return [schema_name]
    if database != url_database:
        return [database]
    return list(dict.fromkeys([database, DEFAULT_SCHEMA_NAME, ""]))


def _quote_name(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _error_code(error: BaseException) -> int | None:
    """The server's error number of a PyMySQL error, None for any other exception."""
    code = error.args[0] if error.args else None
    return code if isinstance(code, int) else None


def _read_timed_out(error: BaseException) -> bool:
    """Whether PyMySQL gave the connection up at read_timeout, with or without TLS."""
    return _error_code(error) == SERVER_LOST and READ_TIMED_OUT.search(str(error)) is not None


def _columns(cursor: Any) -> list[str]:  # noqa: ANN401 - a PyMySQL cursor
    return unique_column_names([column[0] for column in cursor.description or ()])


def _close_without_draining(reader: Any, conn: Connection, *, drain: bool) -> None:  # noqa: ANN401 - a PyMySQL cursor
    """Close ``conn`` without reading the rows the unbuffered cursor ``reader`` left.

    With the appended LIMIT the server sent at most limit + 1 rows, all read, so only the
    end of the result is left, and ``drain`` lets one more fetch read it: the server then
    ends the query cleanly. Otherwise the rest can be millions of rows, which PyMySQL's
    close() would read one by one: the result is marked finished and the connection is
    closed instead, and the server stops the query when it can no longer send. That also
    happens when the fetch for the end gets a row, because the server did not apply the
    LIMIT. Errors here never replace the error of the query.
    """
    result = getattr(reader, "_result", None)
    try:
        if reader is not None:
            if drain and getattr(result, "unbuffered_active", False) and reader.fetchmany(1):
                drain = False
            if not drain and getattr(result, "unbuffered_active", False):
                result.unbuffered_active = False
            reader.close()
    except Exception as error:
        # A connection that broke (2013) cannot be read to the end
        logger.debug("Closing the query's cursor failed", error=str(error))
        # Or the result tries the same read again when it is garbage-collected
        if result is not None:
            result.unbuffered_active = False
    finally:
        try:
            conn.close()
        except Exception as error:
            logger.debug("Closing the query's connection failed", error=str(error))


class MySQLRepository(TablesCacheMixin, SchemaRepositoryPort):
    """MySQL 8 and MariaDB implementation of the schema repository.

    Every connection is read-only for its whole session, and it can run one statement per
    query: PyMySQL does not ask the server for multiple statements.
    """

    tables_cache_version = SCHEMA_CACHE_VERSION

    def __init__(self, connection_string: str, schema_name: str = DEFAULT_SCHEMA_NAME) -> None:
        self._driver = _load_driver()
        self.connection_string = connection_string
        self.database_url = connection_string
        self._connection_params = parse_mysql_url(connection_string)
        url_database = self._connection_params.pop("database")
        self.schema_name = _schema_of(schema_name, url_database)
        if not self.schema_name:
            raise ConfigurationException("The MySQL URL names no database: mysql://user:password@host:3306/database")
        # NLP2SQL_CONNECT_TIMEOUT, unless the URL sets one; with 0 PyMySQL's own, 10 s, applies
        seconds = connect_timeout()
        if seconds and "connect_timeout" not in self._connection_params:
            self._connection_params["connect_timeout"] = seconds
        # NLP2SQL_SCHEMA_TIMEOUT, 0 for none. A schema read's connection also stops waiting a
        # little after it, unless the URL sets read_timeout: PyMySQL reads the server's greeting
        # with read_timeout too, so a server that accepts the connection and never answers
        # does not hang it
        self._schema_timeout = schema_timeout()
        self._schema_read_timeout: int | None = None
        if self._schema_timeout and "read_timeout" not in self._connection_params:
            self._schema_read_timeout = self._schema_timeout + CLIENT_TIMEOUT_MARGIN_SECONDS
        self._initialized = False
        self._cache_dir: Path | None = None
        self._server_version = ""
        self._is_mariadb = False

    # ── Connections ────────────────────────────────────────────────────

    def _get_connection(self, read_timeout: int | None = None, *, name_database: bool = True) -> Connection:
        """A new connection to the schema's database whose transactions are all read-only.

        With ``name_database=False`` the connection names no database: it can list the
        databases when the schema's own does not exist.
        """
        params = dict(self._connection_params)
        if name_database:
            params["database"] = self.schema_name
        if read_timeout is not None:
            params["read_timeout"] = read_timeout
        return self._driver.connect(
            **params,
            cursorclass=self._driver.cursors.DictCursor,
            # nlp2sql only reads: the server refuses a write the SQL safety check misses.
            # It applies to every transaction of the session, not only to the first.
            init_command="SET SESSION TRANSACTION READ ONLY",
            autocommit=False,
            local_infile=False,
            client_flag=0,
        )

    def _execute_query(
        self, query: str, params: Sequence[Any] | None = None, *, schema_read: bool = True
    ) -> list[dict[str, Any]]:
        """Run one metadata query on its own connection.

        A schema read (the default) runs under NLP2SQL_SCHEMA_TIMEOUT; the sample rows of a
        table are not one.
        """
        conn = self._get_connection(read_timeout=self._schema_read_timeout if schema_read else None)
        limits = self._schema_read_limits() if schema_read else []
        try:
            if limits:
                self._fetch(conn, f"SET SESSION {', '.join(limits)}")
            return self._fetch(conn, query, params)
        except Exception as e:
            schema_error = self._schema_read_error(e, limits_set=bool(limits)) if schema_read else None
            if schema_error is None:
                raise
            raise schema_error from e
        finally:
            conn.close()

    def _schema_read_limits(self) -> list[str]:
        """The session variables that stop a schema read at NLP2SQL_SCHEMA_TIMEOUT.

        None before initialize(), which learns whether the server is MySQL or MariaDB, and
        none for a timeout of 0. The statement limit stops the read, waits for a metadata
        lock included, with an error. lock_wait_timeout (the servers' defaults are a year on
        MySQL and a day on MariaDB) is only a backstop, 5 s later: when it ended a lock wait
        first, the servers returned no error and wrong details for the locked table.
        Measured with a 2 s limit, MySQL 8.4 gave the table 4294967295 rows and a size of 0,
        and MariaDB 11.4 gave it no columns, after 12 s.
        """
        seconds = self._schema_timeout
        if not (seconds and self._initialized):
            return []
        if self._is_mariadb:
            statement_limit = f"max_statement_time = {seconds}"
        else:
            statement_limit = f"max_execution_time = {min(seconds * 1000, MAX_EXECUTION_TIME_MS)}"
        return [f"lock_wait_timeout = {self._schema_lock_wait_timeout()}", statement_limit]

    def _schema_lock_wait_timeout(self) -> int:
        """The lock_wait_timeout of a schema read: 5 s past NLP2SQL_SCHEMA_TIMEOUT."""
        return min(self._schema_timeout + CLIENT_TIMEOUT_MARGIN_SECONDS, MAX_LOCK_WAIT_TIMEOUT)

    def _schema_read_error(self, error: Exception, *, limits_set: bool) -> SchemaException | None:
        """The error of a schema read that a time limit stopped, None for any other ``error``.

        It names NLP2SQL_SCHEMA_TIMEOUT only when nlp2sql set the limit (``limits_set``, or
        the read_timeout it chose), else the server's or the URL's limit.
        """
        code, words = _error_code(error), str(error)
        if code in SERVER_LIMITS:
            if not limits_set:
                return SchemaException(schema_limit_error(SERVER_LIMITS[code], words))
            if code == LOCK_WAIT_TIMEOUT:
                # The backstop, 5 s after the statement limit, which did not stop the wait
                return SchemaException(
                    schema_timeout_error(self._schema_timeout, words, waited_seconds=self._schema_lock_wait_timeout())
                )
            return SchemaException(schema_timeout_error(self._schema_timeout, words))
        if _read_timed_out(error) and self._initialized:
            if self._schema_read_timeout is not None:
                return SchemaException(
                    schema_not_answered_error(
                        self._schema_timeout, "NLP2SQL_SCHEMA_TIMEOUT", self._schema_read_timeout, words
                    )
                )
            return SchemaException(schema_limit_error("the read_timeout of the URL", words))
        return None

    @staticmethod
    def _fetch(conn: Connection, query: str, params: Sequence[Any] | None = None) -> list[dict[str, Any]]:
        with conn.cursor() as cursor:
            cursor.execute(query, params)
            return list(cursor.fetchall())

    async def initialize(self) -> None:
        """Check the connection and learn whether the server is MySQL or MariaDB.

        Every connection names the schema's database, so a schema that does not exist
        fails here, before the tables are read or cached.

        Raises:
            SchemaNotFoundException: The schema's database does not exist, or this user may
                not open it (the message names the databases this user can see).
            SchemaException: The server cannot be reached.
        """
        if self._initialized:
            return

        try:
            rows = await asyncio.to_thread(self._execute_query, "SELECT VERSION() AS version")
        except Exception as e:
            if _error_code(e) in (UNKNOWN_DATABASE, DATABASE_ACCESS_DENIED):
                # Reported by the exception, as PostgreSQL's missing schema is: the
                # server's own message would only repeat it, with less in it
                raise await self._missing_schema(e) from e
            logger.error("Failed to initialize MySQL repository", error=str(e))
            hint = " (pip install 'nlp2sql[mysql]' installs it)" if "cryptography" in str(e) else ""
            raise SchemaException(f"Database initialization failed: {e!s}{hint}") from e

        self._server_version = str(rows[0]["version"])
        self._is_mariadb = "mariadb" in self._server_version.lower()
        self._initialized = True
        logger.info("MySQL repository initialized", server="mariadb" if self._is_mariadb else "mysql")

    async def _missing_schema(self, error: Exception) -> SchemaNotFoundException:
        """The error for a schema whose database the connection could not open."""
        schema, user = self.schema_name, self._connection_params["user"]
        if _error_code(error) == UNKNOWN_DATABASE:
            problem = f"Schema '{schema}' does not exist on this server"
        else:
            problem = f"Schema '{schema}' does not exist, or user '{user}' has no access to it"
        problem += " (in MySQL and MariaDB a schema is a database)"

        try:
            available = await asyncio.to_thread(self._available_schemas)
        except Exception as e:
            # The server's answer still says the schema cannot be opened
            logger.warning("Failed to list the databases", error=str(e))
            return SchemaNotFoundException(f"{problem}: {error!s}", {"schema": schema})

        return SchemaNotFoundException(
            f"{problem}. Available schemas: {', '.join(available) or 'none'}",
            {"schema": schema, "available_schemas": available},
        )

    def _available_schemas(self) -> list[str]:
        """The databases this user can see, but the server's own, on a connection that names none."""
        conn = self._get_connection(read_timeout=self._schema_read_timeout, name_database=False)
        try:
            rows = self._fetch(conn, "SELECT SCHEMA_NAME AS name FROM information_schema.SCHEMATA ORDER BY SCHEMA_NAME")
        finally:
            conn.close()
        return [row["name"] for row in rows if row["name"].lower() not in SYSTEM_DATABASES]

    # ── Schema discovery ───────────────────────────────────────────────

    async def get_tables(self, schema_name: str | None = None, force_refresh: bool = False) -> list[TableInfo]:
        """All base tables of the schema, from the disk cache when it is current."""
        if not self._initialized:
            await self.initialize()

        schema = schema_name or self.schema_name
        if not force_refresh:
            cached_tables = self._load_tables_from_cache(schema)
            if cached_tables is not None:
                return cached_tables

        tables = await self._read_tables(schema, "get tables")
        self._save_tables_to_cache(tables, schema)
        return tables

    async def get_table_info(self, table_name: str, schema_name: str | None = None) -> TableInfo:
        """Columns, keys and indexes of one table."""
        if not self._initialized:
            await self.initialize()

        schema = schema_name or self.schema_name
        tables = await self._read_tables(schema, "get table info", names=[table_name])
        if not tables:
            raise SchemaException(f"Table {table_name} not found in schema {schema}")
        return tables[0]

    async def search_tables(self, pattern: str) -> list[TableInfo]:
        """Tables whose name or comment contains ``pattern``, in any case."""
        if not self._initialized:
            await self.initialize()
        return await self._read_tables(self.schema_name, "search tables", pattern=pattern)

    async def get_related_tables(self, table_name: str) -> list[TableInfo]:
        """Tables that reference ``table_name`` or that it references, in the same schema."""
        if not self._initialized:
            await self.initialize()

        query = """
        SELECT TABLE_NAME AS table_name, REFERENCED_TABLE_NAME AS ref_table
        FROM information_schema.KEY_COLUMN_USAGE
        WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_SCHEMA = %s
        AND (TABLE_NAME = %s OR REFERENCED_TABLE_NAME = %s)
        """
        schema = self.schema_name
        try:
            rows = await asyncio.to_thread(self._execute_query, query, (schema, schema, table_name, table_name))
        except Exception as e:
            logger.error("Failed to get related tables", table=table_name, error=str(e))
            raise SchemaException(f"Failed to get related tables: {e!s}") from e

        related = sorted({name for row in rows for name in (row["table_name"], row["ref_table"])} - {table_name})
        if not related:
            return []
        return await self._read_tables(schema, "get related tables", names=related)

    async def get_schema_metadata(self) -> SchemaMetadata:
        """Name, server version, table count and size of the schema."""
        if not self._initialized:
            await self.initialize()

        query = """
        SELECT COUNT(*) AS total_tables, SUM(DATA_LENGTH + INDEX_LENGTH) AS total_size
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'
        """
        try:
            rows = await asyncio.to_thread(self._execute_query, query, (self.schema_name,))
        except Exception as e:
            logger.error("Failed to get schema metadata", error=str(e))
            raise SchemaException(f"Failed to get schema metadata: {e!s}") from e

        return SchemaMetadata(
            database_name=self.schema_name,
            database_type=DIALECT,
            version=self._server_version,
            total_tables=rows[0]["total_tables"],
            total_size_bytes=int(rows[0]["total_size"] or 0),
            last_analyzed=datetime.now(),
            custom_metadata={"server": "mariadb" if self._is_mariadb else "mysql"},
        )

    async def get_table_sample_data(self, table_name: str, limit: int = 5) -> list[dict[str, Any]]:
        """The first ``limit`` rows of a table."""
        if not self._initialized:
            await self.initialize()

        # Names are quoted here; the row count is sent as a parameter
        query = f"SELECT * FROM {_quote_name(self.schema_name)}.{_quote_name(table_name)} LIMIT %s"  # noqa: S608
        try:
            return await asyncio.to_thread(self._execute_query, query, (int(limit),), schema_read=False)
        except Exception as e:
            logger.error("Failed to get sample data", table=table_name, error=str(e))
            raise SchemaException(f"Failed to get sample data: {e!s}") from e

    # ── Reading information_schema ─────────────────────────────────────

    async def _read_tables(
        self, schema: str, action: str, names: list[str] | None = None, pattern: str | None = None
    ) -> list[TableInfo]:
        try:
            start_time = time.time()
            tables = await asyncio.to_thread(self._read_tables_sync, schema, names, pattern)
        except Exception as e:
            logger.error(f"Failed to {action}", schema=schema, error=str(e))
            raise SchemaException(f"Failed to {action}: {e!s}") from e

        elapsed_ms = round((time.time() - start_time) * 1000, 2)
        logger.info("Tables read from information_schema", count=len(tables), elapsed_ms=elapsed_ms)
        return tables

    def _read_tables_sync(self, schema: str, names: list[str] | None, pattern: str | None) -> list[TableInfo]:
        """Tables with their columns, keys and indexes: four queries on one connection.

        The number of queries does not grow with the number of tables.
        """
        conn = self._get_connection(read_timeout=self._schema_read_timeout)
        limits = self._schema_read_limits()
        try:
            # MySQL 8 answers TABLE_ROWS and the sizes from statistics it caches for a day by
            # default; 0 reads them from the storage engine
            session = limits if self._is_mariadb else ["information_schema_stats_expiry = 0", *limits]
            if session:
                self._fetch(conn, f"SET SESSION {', '.join(session)}")

            table_rows = self._fetch(conn, *self._tables_query(schema, names, pattern))
            if not table_rows:
                return []

            found = [row["table_name"] for row in table_rows]
            narrow = found if (names is not None or pattern is not None) else None
            if narrow is not None and len(narrow) > MAX_NAMES_IN_QUERY:
                narrow = None
            column_rows = self._fetch(conn, *self._columns_query(schema, narrow))
            index_rows = self._fetch(conn, *self._indexes_query(schema, narrow))
            foreign_key_rows = self._fetch(conn, *self._foreign_keys_query(schema, narrow))
        except Exception as e:
            schema_error = self._schema_read_error(e, limits_set=bool(limits))
            if schema_error is None:
                raise
            raise schema_error from e
        finally:
            conn.close()

        return self._assemble(schema, table_rows, column_rows, index_rows, foreign_key_rows)

    @staticmethod
    def _names_filter(names: list[str] | None) -> tuple[str, list[str]]:
        if names is None:
            return "", []
        return f" AND TABLE_NAME IN ({', '.join(['%s'] * len(names))})", list(names)

    def _tables_query(self, schema: str, names: list[str] | None, pattern: str | None) -> tuple[str, list[Any]]:
        # TABLE_ROWS is the storage engine's estimate for InnoDB, like PostgreSQL's reltuples.
        # Every column has an alias: MySQL returns these names in upper case, MariaDB in lower.
        query = """
        SELECT TABLE_NAME AS table_name, TABLE_ROWS AS row_count,
               DATA_LENGTH + INDEX_LENGTH AS size_bytes, TABLE_COMMENT AS table_comment
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'
        """
        params: list[Any] = [schema]
        name_filter, name_params = self._names_filter(names)
        query += name_filter
        params += name_params
        if pattern is not None:
            # LOWER on both sides: MySQL compares these names with a case-sensitive collation
            query += " AND (LOWER(TABLE_NAME) LIKE LOWER(%s) OR LOWER(TABLE_COMMENT) LIKE LOWER(%s))"
            params += [f"%{pattern}%", f"%{pattern}%"]
        return query + " ORDER BY TABLE_NAME", params

    def _columns_query(self, schema: str, names: list[str] | None) -> tuple[str, list[Any]]:
        name_filter, name_params = self._names_filter(names)
        query = f"""
        SELECT TABLE_NAME AS table_name, COLUMN_NAME AS column_name, COLUMN_TYPE AS data_type,
               IS_NULLABLE AS is_nullable, COLUMN_DEFAULT AS column_default,
               CHARACTER_MAXIMUM_LENGTH AS max_length, NUMERIC_PRECISION AS numeric_precision,
               NUMERIC_SCALE AS numeric_scale, COLUMN_COMMENT AS column_comment
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s{name_filter}
        ORDER BY TABLE_NAME, ORDINAL_POSITION
        """  # noqa: S608 - only %s placeholders are interpolated
        return query, [schema, *name_params]

    def _indexes_query(self, schema: str, names: list[str] | None) -> tuple[str, list[Any]]:
        name_filter, name_params = self._names_filter(names)
        query = f"""
        SELECT TABLE_NAME AS table_name, INDEX_NAME AS index_name, COLUMN_NAME AS column_name,
               NON_UNIQUE AS non_unique
        FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = %s{name_filter}
        ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX
        """  # noqa: S608 - only %s placeholders are interpolated
        return query, [schema, *name_params]

    def _foreign_keys_query(self, schema: str, names: list[str] | None) -> tuple[str, list[Any]]:
        name_filter, name_params = self._names_filter(names)
        # same_schema: compared by the server, which may spell the name of a database otherwise
        # than the schema it was asked for (lower_case_table_names)
        query = f"""
        SELECT TABLE_NAME AS table_name, COLUMN_NAME AS column_name,
               REFERENCED_TABLE_NAME AS ref_table, REFERENCED_COLUMN_NAME AS ref_column,
               CONSTRAINT_NAME AS constraint_name, REFERENCED_TABLE_SCHEMA AS ref_schema,
               REFERENCED_TABLE_SCHEMA = TABLE_SCHEMA AS same_schema
        FROM information_schema.KEY_COLUMN_USAGE
        WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_NAME IS NOT NULL{name_filter}
        ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION
        """  # noqa: S608 - only %s placeholders are interpolated
        return query, [schema, *name_params]

    def _column_default(self, value: str | None) -> str | None:
        # MariaDB writes the default as an expression: NULL for none, 'text' for a string
        if self._is_mariadb and value == "NULL":
            return None
        return value

    def _assemble(
        self,
        schema: str,
        table_rows: list[dict[str, Any]],
        column_rows: list[dict[str, Any]],
        index_rows: list[dict[str, Any]],
        foreign_key_rows: list[dict[str, Any]],
    ) -> list[TableInfo]:
        now = datetime.now()
        tables = {
            row["table_name"]: TableInfo(
                name=row["table_name"],
                schema=schema,
                columns=[],
                primary_keys=[],
                foreign_keys=[],
                indexes=[],
                row_count=int(row["row_count"] or 0),
                size_bytes=int(row["size_bytes"] or 0),
                description=row["table_comment"] or None,
                last_updated=now,
            )
            for row in table_rows
        }

        for row in column_rows:
            table = tables.get(row["table_name"])
            if table is None:
                continue
            table.columns.append(
                {
                    "name": row["column_name"],
                    "type": row["data_type"],
                    "nullable": row["is_nullable"] == "YES",
                    "default": self._column_default(row["column_default"]),
                    "max_length": row["max_length"],
                    "precision": row["numeric_precision"],
                    "scale": row["numeric_scale"],
                    "description": row["column_comment"] or None,
                }
            )

        indexes: dict[tuple[str, str], dict[str, Any]] = {}
        for row in index_rows:
            table = tables.get(row["table_name"])
            if table is None:
                continue
            key = (row["table_name"], row["index_name"])
            if key not in indexes:
                indexes[key] = {
                    "name": row["index_name"],
                    "columns": [],
                    "unique": not row["non_unique"],
                    "primary": row["index_name"] == "PRIMARY",
                }
                table.indexes.append(indexes[key])
            indexes[key]["columns"].append(row["column_name"])
            if row["index_name"] == "PRIMARY":
                table.primary_keys.append(row["column_name"])

        for row in foreign_key_rows:
            table = tables.get(row["table_name"])
            if table is None:
                continue
            table.foreign_keys.append(
                {
                    "column": row["column_name"],
                    "ref_table": row["ref_table"],
                    "ref_column": row["ref_column"],
                    "constraint_name": row["constraint_name"],
                    "ref_schema": schema if row["same_schema"] else row["ref_schema"],
                }
            )

        return list(tables.values())

    # ── Query execution ────────────────────────────────────────────────

    async def execute_query(
        self,
        sql: str,
        limit: int | None = DEFAULT_QUERY_ROWS,
        timeout_seconds: int = 30,
    ) -> dict[str, Any]:
        """Execute a read-only SQL query and return results.

        With a limit, the query runs on an unbuffered cursor: at most ``limit + 1`` rows
        are read and ``limit`` are returned. ``LIMIT limit + 1`` is appended when the outer
        query has no LIMIT, FETCH or OFFSET. Otherwise the rows past ``limit + 1`` are not
        read: the connection is closed under them, and the server stops the query when it
        can no longer send, which it counts in Aborted_clients.

        Args:
            sql: The SQL query to execute (must be SELECT/WITH/EXPLAIN)
            limit: Most rows to return, 1000 by default. None returns every row and runs
                the SQL unchanged.
            timeout_seconds: Query timeout in seconds (default: 30)

        Returns:
            Dictionary with results, columns, row_count and execution_time_ms; truncated,
            True when the query had more than ``limit`` rows; row_limit, the limit; and
            executed_sql, the SQL that ran

        Raises:
            TypeError: If limit is not a whole number or None
            ValueError: If limit is below 1
            SecurityException: If query contains prohibited operations
            SchemaException: If query execution fails; ``details["executed_sql"]`` is
                the SQL that ran
        """
        limit = check_max_rows(limit, name="limit")
        if not self._initialized:
            await self.initialize()

        # The check reads the text as the server gets it
        yen_is_a_backslash = self._connection_params["charset"].lower() in YEN_IS_A_BACKSLASH
        received = sql.replace("\u00a5", "\\") if yen_is_a_backslash else sql
        is_safe, error_message = is_safe_query(received, dialect=DIALECT)
        if not is_safe:
            logger.warning("Unsafe query rejected", sql=sql[:100], reason=error_message)
            raise SecurityException(f"Query rejected: {error_message}")

        # LIMIT limit + 1 lets the server stop early, and shows whether rows were left out
        executed_sql = sql if limit is None else apply_row_limit(sql, limit + 1, dialect=DIALECT)
        timeout_seconds = int(timeout_seconds)

        def _run_query() -> dict[str, Any]:
            start_time = time.time()
            conn = self._get_connection(read_timeout=timeout_seconds + CLIENT_TIMEOUT_MARGIN_SECONDS)
            reader = None
            # Read the end of the result only when the server sent at most limit + 1 rows, all read
            drain = False
            try:
                # Buffered, and done before the unbuffered cursor runs anything
                with conn.cursor() as cursor:
                    if self._is_mariadb:
                        cursor.execute(f"SET SESSION max_statement_time = {timeout_seconds}")
                    else:
                        cursor.execute(f"SET SESSION max_execution_time = {timeout_seconds * 1000}")
                # Rows as tuples: with two columns of one name, PyMySQL's DictCursor gives
                # the second one another key (o.id, .total), and a third takes that key too
                if limit is None:
                    with conn.cursor(self._driver.cursors.Cursor) as cursor:
                        # No arguments: a % in the query is SQL, not a placeholder
                        cursor.execute(executed_sql)
                        rows, truncated = list(cursor.fetchall()), False
                        columns = _columns(cursor)
                else:
                    reader = conn.cursor(self._driver.cursors.SSCursor)
                    reader.execute(executed_sql)
                    # fetchmany() gives () when there are no rows
                    rows, truncated = cut_rows(list(reader.fetchmany(limit + 1)), limit)
                    columns = _columns(reader)
                    drain = executed_sql != sql

                return {
                    "results": [dict(zip(columns, row, strict=True)) for row in rows],
                    "columns": columns,
                    "row_count": len(rows),
                    "execution_time_ms": round((time.time() - start_time) * 1000, 2),
                    "truncated": truncated,
                    "row_limit": limit,
                    "executed_sql": executed_sql,
                }
            finally:
                # Closing rolls the transaction back and ends the session with its settings
                _close_without_draining(reader, conn, drain=drain)

        try:
            result = await asyncio.to_thread(_run_query)
        except Exception as e:
            logger.error("Query execution failed", error=str(e), sql=sql[:100])
            # The error can quote the LIMIT added here: the SQL that ran goes with it
            raise SchemaException(self._execution_error(e, timeout_seconds), {"executed_sql": executed_sql}) from e

        logger.info(
            "Query executed successfully",
            row_count=result["row_count"],
            execution_time_ms=result["execution_time_ms"],
        )
        return result

    @staticmethod
    def _execution_error(error: BaseException, timeout_seconds: int) -> str:
        """The message of a failed query; for a timeout it names the limit."""
        if _error_code(error) in STATEMENT_TIMEOUT_ERRORS:
            return statement_timeout_error(timeout_seconds, str(error))
        if _read_timed_out(error):
            return client_timeout_error(timeout_seconds, timeout_seconds + CLIENT_TIMEOUT_MARGIN_SECONDS, str(error))
        return f"Query execution failed: {error!s}"
