"""PostgreSQL repository for schema management.

Uses psycopg2 (sync) with asyncio.to_thread() wrappers for event-loop-safe
database access. This pattern avoids asyncpg's event loop binding issues
when nlp2sql is called from synchronous contexts (e.g., sync-to-async bridges).
"""

import asyncio
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import psycopg2
from psycopg2 import sql as psycopg2_sql
from psycopg2.extras import RealDictCursor

from ..core.row_limit import check_max_rows
from ..core.sql_safety import DEFAULT_QUERY_ROWS, apply_row_limit, is_explain, is_safe_query, literal_outer_limit
from ..core.statement_timeout import (
    client_timeout_error,
    is_postgres_statement_timeout,
    postgres_schema_read_error,
    statement_timeout_error,
)
from ..exceptions import ConfigurationException, SchemaException, SchemaNotFoundException, SecurityException
from ..ports.schema_repository import SchemaMetadata, SchemaRepositoryPort, TableInfo
from ..utils.logger import get_logger
from ..utils.redaction import UNREADABLE_URL
from ._client_limit import ServerNotAnsweringError, client_limit, schema_read_limit
from ._psycopg2_rows import check_as_sent, read_rows
from ._tables_cache import SCHEMA_CACHE_TTL_HOURS, TablesCacheMixin  # noqa: F401 (TTL re-exported)
from ._timeouts import (
    add_libpq_connect_timeout,
    client_timeout,
    libpq_schema_limit,
    libpq_schema_timeout,
    libpq_schema_timeout_statement,
)

logger = get_logger(__name__)

# Cache configuration
# v2: pg_catalog queries (Issue #32); v2.1: row_count is estimated rows; v2.2: size_bytes is
# estimated from relpages (#164), and foreign keys name the schema of the referenced table,
# without the copies made for partitions (#159)
SCHEMA_CACHE_VERSION = "2.2"

# row_count is the planner's estimate, pg_class.reltuples: kept current by autovacuum and
# ANALYZE, and replicated to read replicas. A table never analyzed has none (-1 since
# PostgreSQL 14, 0 before), so it falls back to the live-row counter of pg_stat_user_tables,
# which a replica or a crash recovery resets to 0. It used to be n_tup_ins + n_tup_upd +
# n_tup_del: writes since the last statistics reset, not rows.

# The schema reads take no lock on a table (#164). pg_total_relation_size() opens the table, and
# so does pg_get_expr() given the table's oid, on every PostgreSQL version: both wait behind
# an ACCESS EXCLUSIVE lock (a migration, VACUUM FULL), and behind one that is only queued
# behind an open reader. A connect() under such a lock waited as long as it was held.


def _estimated_size(table: str) -> str:
    """The size in bytes of the table aliased ``table``, from pg_class.relpages.

    Its own pages, its TOAST table's and its indexes', as pg_total_relation_size() counts them
    without the free space and visibility maps. relpages is an estimate, like reltuples: VACUUM,
    ANALYZE and CREATE INDEX update it. A table never vacuumed nor analyzed (reltuples -1, since
    PostgreSQL 14) has none, and gets NULL rather than a size of 0.
    """
    return f"""CASE WHEN {table}.reltuples < 0 THEN NULL ELSE (
                    {table}.relpages
                    + COALESCE((SELECT toast.relpages FROM pg_class toast WHERE toast.oid = {table}.reltoastrelid), 0)
                    + COALESCE((SELECT SUM(ic.relpages) FROM pg_index ix JOIN pg_class ic ON ic.oid = ix.indexrelid
                                WHERE ix.indrelid = {table}.oid), 0)
                )::bigint * current_setting('block_size')::bigint END"""  # noqa: S608 - only an alias is interpolated


# pg_class aliased c, and tc in get_related_tables()
TABLE_SIZE = _estimated_size("c")
RELATED_TABLE_SIZE = _estimated_size("tc")

# A column default deparsed without the table's oid, which needs no lock, unless the
# expression reads a column of the table (a Var node, as in a generated column), which only
# the oid resolves. strpos, not LIKE: the queries go through psycopg2's % parameters.
COLUMN_DEFAULT = "pg_get_expr(d.adbin, CASE WHEN strpos(d.adbin::text, '{VAR ') > 0 THEN d.adrelid ELSE 0 END)"

# The schemas a user can name: PostgreSQL's own (pg_catalog, pg_toast, pg_temp_N, ...)
# and information_schema are left out
USER_SCHEMAS_QUERY = """
SELECT nspname
FROM pg_namespace
WHERE left(nspname, 3) <> 'pg_' AND nspname <> 'information_schema'
ORDER BY nspname
"""


class PostgreSQLRepository(TablesCacheMixin, SchemaRepositoryPort):
    """PostgreSQL implementation of schema repository.

    Uses psycopg2 directly with asyncio.to_thread() for maximum compatibility
    across sync and async calling contexts. Each query gets a fresh connection,
    avoiding event loop binding issues from asyncpg.
    """

    tables_cache_version = SCHEMA_CACHE_VERSION

    def __init__(self, connection_string: str, schema_name: str = "public"):
        self.connection_string = connection_string
        self.database_url = connection_string
        self.schema_name = schema_name
        self._connection_params = self._parse_connection_string(connection_string)
        add_libpq_connect_timeout(self._connection_params)
        # The statement_timeout of a schema read, NLP2SQL_SCHEMA_TIMEOUT; 0 when nlp2sql sets none
        self._schema_timeout = libpq_schema_timeout(self._connection_params)
        # The client stops waiting for a schema read a little after it, or after the user's own
        self._schema_limit = libpq_schema_limit(self._connection_params)
        self._initialized = False
        # Schemas pg_namespace has: each is looked up once
        self._schemas_found: set[str] = set()
        self._cache_dir: Optional[Path] = None

    def _parse_connection_string(self, conn_str: str) -> Dict[str, Any]:
        """Parse connection string into psycopg2 parameters.

        Uses urllib.parse.urlparse to correctly handle query parameters,
        URL-encoded characters in passwords, and all supported schemes
        (postgresql://, postgres://).
        """
        from urllib.parse import urlparse, parse_qs, unquote

        # Normalize postgres:// to postgresql:// for urlparse
        if conn_str.startswith("postgres://"):
            conn_str = "postgresql://" + conn_str[len("postgres://"):]

        # urlparse reports a bad port by repeating it, and with a / ? or # in the password
        # that "port" is a piece of the password
        try:
            parsed = urlparse(conn_str)
            port = parsed.port
        except ValueError:
            raise ConfigurationException(UNREADABLE_URL.format(database="PostgreSQL")) from None

        params = {
            "host": parsed.hostname or "localhost",
            "port": port or 5432,
            "database": parsed.path.lstrip("/") if parsed.path else "",
            "user": unquote(parsed.username or ""),
            "password": unquote(parsed.password or ""),
            "sslmode": "prefer",
        }

        # Honor query parameters (e.g., ?sslmode=require&connect_timeout=10)
        query_params = parse_qs(parsed.query)
        for key, values in query_params.items():
            params[key] = values[0]

        return params

    def _get_connection(self):
        """Create a new database connection whose transactions are read-only."""
        conn = psycopg2.connect(**self._connection_params)
        # nlp2sql only reads: the database refuses a write the SQL safety check misses
        conn.set_session(readonly=True)
        return conn

    def _execute_query(self, query: str, params=None, *, schema_read: bool = True) -> List[Dict]:
        """Execute a query and return results as list of dicts.

        A schema read (the default) runs under NLP2SQL_SCHEMA_TIMEOUT; the sample rows of a
        table are not one.
        """
        conn = self._get_connection()
        try:
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            if schema_read:
                self._execute_schema_read(conn, cursor, query, params)
            else:
                cursor.execute(query, params)
            results = cursor.fetchall()
            cursor.close()
            return [dict(row) for row in results]
        finally:
            conn.close()

    def _execute_schema_read(
        self,
        conn: "psycopg2.extensions.connection",
        cursor: "psycopg2.extensions.cursor",
        query: str,
        params: object = None,
    ) -> None:
        """Execute ``query`` on ``cursor`` with the statement_timeout of a schema read.

        ``SET LOCAL statement_timeout = <ms>`` goes in the same execute as the query: no
        extra round trip, and the transaction that set_session(readonly=True) begins ends it.

        Raises:
            SchemaException: A time limit stopped the read, the server's or, when it did not
                answer, the client's; the message names it.
            Exception: Any other error, as psycopg2 raised it.
        """
        timeout_statement = libpq_schema_timeout_statement(self._schema_timeout)
        started = time.monotonic()
        try:
            with schema_read_limit(conn, self._schema_limit):
                cursor.execute(f"{timeout_statement}; {query}" if timeout_statement else query, params)
        except Exception as e:
            message = postgres_schema_read_error(
                e, elapsed_seconds=time.monotonic() - started, timeout_seconds=self._schema_timeout
            )
            if message is None:
                raise
            raise SchemaException(message) from e

    def _execute_query_one(self, query: str, params=None) -> Optional[Dict]:
        """Execute a query and return one result as dict."""
        results = self._execute_query(query, params)
        return results[0] if results else None

    # ── Connection lifecycle ───────────────────────────────────────────

    async def initialize(self) -> None:
        """Initialize database connections."""
        if self._initialized:
            return

        try:

            def test_connection():
                conn = self._get_connection()
                try:
                    with schema_read_limit(conn, self._schema_limit):
                        cursor = conn.cursor()
                        cursor.execute("SELECT 1")
                        cursor.close()
                finally:
                    conn.close()

            await asyncio.to_thread(test_connection)

            self._initialized = True
            logger.info("PostgreSQL repository initialized")

        except Exception as e:
            logger.error("Failed to initialize PostgreSQL repository", error=str(e))
            raise SchemaException(f"Database initialization failed: {e!s}")

    # ── Schema existence ───────────────────────────────────────────────

    async def _ensure_schema(self, schema: str) -> None:
        """Raise SchemaNotFoundException if ``schema`` is not in pg_namespace.

        get_tables() calls this when it finds no tables: a schema that does not exist has
        none either. A schema with tables is never looked up, and one that exists is looked
        up once. initialize() does not check the schema, so that SQL that names its schemas
        still runs on a database without the repository's schema (by default "public"), as
        in 0.2.3.

        Raises:
            SchemaNotFoundException: The schema does not exist; the message names the
                schemas that do.
            SchemaException: The lookup failed.
        """
        if schema in self._schemas_found:
            return

        try:
            database, available = await asyncio.to_thread(self._find_schema, schema)
        except Exception as e:
            logger.error("Failed to look the schema up", schema=schema, error=str(e))
            raise SchemaException(f"Failed to check that schema '{schema}' exists: {e!s}") from e

        if available is not None:
            raise SchemaNotFoundException(
                f"Schema '{schema}' does not exist in database '{database}'. "
                f"Available schemas: {', '.join(available) or 'none'}",
                {"schema": schema, "database": database, "available_schemas": available},
            )
        self._schemas_found.add(schema)

    def _find_schema(self, schema: str) -> tuple[str, list[str] | None]:
        """The database's name, and None if the schema exists, else the schemas that do."""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            self._execute_schema_read(
                conn,
                cursor,
                "SELECT current_database(), EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = %s)",
                (schema,),
            )
            database, exists = cursor.fetchone()
            if exists:
                return database, None
            self._execute_schema_read(conn, cursor, USER_SCHEMAS_QUERY)
            return database, [row[0] for row in cursor.fetchall()]
        finally:
            conn.close()

    # ── Schema discovery ───────────────────────────────────────────────

    async def get_tables(self, schema_name: Optional[str] = None, force_refresh: bool = False) -> List[TableInfo]:
        """Get all tables in the schema using hybrid bulk query + disk cache.

        Args:
            schema_name: Schema name to query (defaults to self.schema_name)
            force_refresh: If True, bypass cache and fetch fresh data

        Returns:
            List of TableInfo objects

        Raises:
            SchemaNotFoundException: The schema read has no tables because it does not
                exist. One that exists and has none gives an empty list.
        """
        if not self._initialized:
            await self.initialize()

        schema = schema_name or self.schema_name

        # Step 1: Try to load from cache (unless force_refresh)
        if not force_refresh:
            cached_tables = self._load_tables_from_cache(schema)
            if cached_tables is not None:
                return cached_tables

        # Step 2: Execute bulk query
        logger.info("Fetching tables with bulk query...", schema=schema)
        tables = await self._get_tables_bulk(schema)
        if not tables:
            # A schema that does not exist has no tables either: say which one it is
            await self._ensure_schema(schema)

        # Step 3: Save to cache
        self._save_tables_to_cache(tables, schema)

        return tables

    async def _get_tables_bulk(self, schema: str) -> List[TableInfo]:
        """Fetch all tables with columns and primary keys in a single bulk query.

        This replaces the N+1 query pattern (1 + N*2 queries) with a single
        JOIN query, significantly improving performance for large schemas.
        """
        # Uses pg_catalog instead of information_schema to avoid ownership-based
        # filtering that hides tables from non-owner users (Issue #32).
        # Uses %(schema)s named params since :schema appears 6 times in the CTEs.
        bulk_query = f"""
        WITH table_info AS (
            SELECT
                c.relname AS table_name,
                n.nspname AS table_schema,
                obj_description(c.oid) AS table_comment,
                {TABLE_SIZE} AS size_bytes,
                CASE WHEN c.reltuples > 0 THEN c.reltuples::bigint ELSE COALESCE(s.n_live_tup, 0) END AS row_count
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
            WHERE n.nspname = %(schema)s
            AND c.relkind = 'r'
        ),
        columns_info AS (
            SELECT
                cls.relname AS table_name,
                a.attname AS column_name,
                pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
                CASE WHEN a.attnotnull THEN 'NO' ELSE 'YES' END AS is_nullable,
                {COLUMN_DEFAULT} AS column_default,
                CASE
                    WHEN a.atttypid IN (1043, 1042) THEN a.atttypmod - 4
                    ELSE NULL
                END AS character_maximum_length,
                CASE
                    WHEN a.atttypid = 21 THEN 16
                    WHEN a.atttypid = 23 THEN 32
                    WHEN a.atttypid = 20 THEN 64
                    WHEN a.atttypid = 1700 AND a.atttypmod >= 0 THEN ((a.atttypmod - 4) >> 16) & 65535
                    ELSE NULL
                END AS numeric_precision,
                CASE
                    WHEN a.atttypid = 1700 AND a.atttypmod >= 0 THEN (a.atttypmod - 4) & 65535
                    ELSE NULL
                END AS numeric_scale,
                a.attnum AS ordinal_position,
                col_description(cls.oid, a.attnum) AS column_comment
            FROM pg_class cls
            JOIN pg_namespace ns ON ns.oid = cls.relnamespace
            JOIN pg_attribute a ON a.attrelid = cls.oid
            LEFT JOIN pg_attrdef d ON d.adrelid = cls.oid AND d.adnum = a.attnum
            WHERE ns.nspname = %(schema)s
            AND cls.relkind = 'r'
            AND a.attnum > 0
            AND NOT a.attisdropped
        ),
        primary_keys AS (
            SELECT
                c.relname AS table_name,
                array_agg(a.attname ORDER BY k.ordinality) AS pk_columns
            FROM pg_constraint con
            JOIN pg_class c ON c.oid = con.conrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS k(attnum, ordinality)
            JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
            WHERE n.nspname = %(schema)s
            AND con.contype = 'p'
            GROUP BY c.relname
        ),
        foreign_keys AS (
            SELECT
                c.relname AS table_name,
                a.attname AS column_name,
                refc.relname AS ref_table,
                refa.attname AS ref_column,
                con.conname AS constraint_name,
                refn.nspname AS ref_schema
            FROM pg_constraint con
            JOIN pg_class c ON c.oid = con.conrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_class refc ON refc.oid = con.confrelid
            JOIN pg_namespace refn ON refn.oid = refc.relnamespace
            CROSS JOIN LATERAL unnest(con.conkey, con.confkey)
                WITH ORDINALITY AS k(attnum, refattnum, ordinality)
            JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
            JOIN pg_attribute refa ON refa.attrelid = con.confrelid AND refa.attnum = k.refattnum
            WHERE n.nspname = %(schema)s
            AND con.contype = 'f'
            -- PostgreSQL 12+ copies a foreign key to a partitioned table for each partition,
            -- under another name: only the key to the partitioned table is read
            AND NOT EXISTS (
                SELECT 1
                FROM pg_inherits inh
                JOIN pg_constraint parent_key ON parent_key.confrelid = inh.inhparent
                WHERE inh.inhrelid = con.confrelid
                AND parent_key.conrelid = con.conrelid
                AND parent_key.contype = 'f'
                AND parent_key.conkey = con.conkey
            )
        )
        SELECT
            t.table_name,
            t.table_schema,
            t.table_comment,
            t.size_bytes,
            t.row_count,
            c.column_name,
            c.data_type,
            c.is_nullable,
            c.column_default,
            c.character_maximum_length,
            c.numeric_precision,
            c.numeric_scale,
            c.column_comment,
            c.ordinal_position,
            pk.pk_columns,
            fk.column_name as fk_column,
            fk.ref_table,
            fk.ref_column,
            fk.constraint_name as fk_constraint,
            fk.ref_schema
        FROM table_info t
        LEFT JOIN columns_info c ON t.table_name = c.table_name
        LEFT JOIN primary_keys pk ON t.table_name = pk.table_name
        LEFT JOIN foreign_keys fk ON t.table_name = fk.table_name AND c.column_name = fk.column_name
        ORDER BY t.table_name, c.ordinal_position
        """  # noqa: S608 - only constant SQL is interpolated

        try:
            start_time = time.time()
            rows = await asyncio.to_thread(self._execute_query, bulk_query, {"schema": schema})

            elapsed_ms = round((time.time() - start_time) * 1000, 2)
            logger.info("Bulk query completed", rows=len(rows), elapsed_ms=elapsed_ms)

            # Process rows and group by table
            tables_dict: Dict[str, Dict[str, Any]] = {}
            for row in rows:
                table_name = row["table_name"]

                if table_name not in tables_dict:
                    pk_columns = row["pk_columns"]
                    tables_dict[table_name] = {
                        "name": table_name,
                        "schema": row["table_schema"],
                        "description": row["table_comment"],
                        "size_bytes": row["size_bytes"],
                        "row_count": row["row_count"],
                        "columns": [],
                        "primary_keys": list(pk_columns) if pk_columns else [],
                        "foreign_keys": [],
                        "indexes": [],
                        "_seen_columns": set(),
                        "_seen_fks": set(),
                    }

                # Add column (avoiding duplicates from FK join)
                col_name = row["column_name"]
                if col_name and col_name not in tables_dict[table_name]["_seen_columns"]:
                    tables_dict[table_name]["_seen_columns"].add(col_name)
                    tables_dict[table_name]["columns"].append(
                        {
                            "name": col_name,
                            "type": row["data_type"],
                            "nullable": row["is_nullable"] == "YES",
                            "default": row["column_default"],
                            "max_length": row["character_maximum_length"],
                            "precision": row["numeric_precision"],
                            "scale": row["numeric_scale"],
                            "description": row["column_comment"],
                        }
                    )

                # Add foreign key (if present and not seen)
                fk_column = row["fk_column"]
                fk_constraint = row["fk_constraint"]
                if fk_column and fk_constraint:
                    fk_key = f"{fk_constraint}:{fk_column}"
                    if fk_key not in tables_dict[table_name]["_seen_fks"]:
                        tables_dict[table_name]["_seen_fks"].add(fk_key)
                        tables_dict[table_name]["foreign_keys"].append(
                            {
                                "column": fk_column,
                                "ref_table": row["ref_table"],
                                "ref_column": row["ref_column"],
                                "constraint_name": fk_constraint,
                                "ref_schema": row["ref_schema"],
                            }
                        )

            # Convert to TableInfo objects
            tables = []
            for table_data in tables_dict.values():
                # Remove internal tracking fields
                del table_data["_seen_columns"]
                del table_data["_seen_fks"]

                tables.append(
                    TableInfo(
                        name=table_data["name"],
                        schema=table_data["schema"],
                        columns=table_data["columns"],
                        primary_keys=table_data["primary_keys"],
                        foreign_keys=table_data["foreign_keys"],
                        indexes=table_data["indexes"],
                        row_count=table_data["row_count"],
                        size_bytes=table_data["size_bytes"],
                        description=table_data["description"],
                        last_updated=datetime.now(),
                    )
                )

            logger.info("Tables processed from bulk query", count=len(tables))
            return tables

        except Exception as e:
            logger.error("Bulk query failed", error=str(e))
            raise SchemaException(f"Failed to get tables: {e!s}")

    async def get_table_info(self, table_name: str, schema_name: Optional[str] = None) -> TableInfo:
        """Get detailed information about a specific table."""
        if not self._initialized:
            await self.initialize()

        schema = schema_name or self.schema_name

        try:
            table_query = f"""
            SELECT
                c.relname AS table_name,
                n.nspname AS table_schema,
                obj_description(c.oid) AS table_comment,
                {TABLE_SIZE} AS size_bytes,
                CASE WHEN c.reltuples > 0 THEN c.reltuples::bigint ELSE COALESCE(s.n_live_tup, 0) END AS row_count
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
            WHERE c.relname = %s AND n.nspname = %s
            AND c.relkind = 'r'
            """  # noqa: S608 - only constant SQL is interpolated

            row = await asyncio.to_thread(self._execute_query_one, table_query, (table_name, schema))
            table = await self._build_table_info(row, schema) if row else None

        except Exception as e:
            logger.error("Failed to get table info", table=table_name, error=str(e))
            raise SchemaException(f"Failed to get table info: {e!s}")

        if table is None:
            raise SchemaException(f"Table {table_name} not found in schema {schema}")
        return table

    async def search_tables(self, pattern: str) -> List[TableInfo]:
        """Search tables by name pattern."""
        if not self._initialized:
            await self.initialize()

        query = f"""
        SELECT
            c.relname AS table_name,
            n.nspname AS table_schema,
            obj_description(c.oid) AS table_comment,
            {TABLE_SIZE} AS size_bytes,
            CASE WHEN c.reltuples > 0 THEN c.reltuples::bigint ELSE COALESCE(s.n_live_tup, 0) END AS row_count
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
        WHERE n.nspname = %s
        AND c.relkind = 'r'
        AND (c.relname ILIKE %s OR obj_description(c.oid) ILIKE %s)
        ORDER BY c.relname
        """  # noqa: S608 - only constant SQL is interpolated

        try:
            rows = await asyncio.to_thread(
                self._execute_query, query, (self.schema_name, f"%{pattern}%", f"%{pattern}%")
            )

            tables = []
            for row in rows:
                table_info = await self._build_table_info(row, self.schema_name)
                tables.append(table_info)

            return tables

        except Exception as e:
            logger.error("Failed to search tables", pattern=pattern, error=str(e))
            raise SchemaException(f"Failed to search tables: {e!s}")

    async def get_related_tables(self, table_name: str) -> List[TableInfo]:
        """Get tables related through foreign keys."""
        if not self._initialized:
            await self.initialize()

        # Uses %(name)s named params since :table_name and :schema each appear twice
        query = f"""
        WITH related_tables AS (
            -- Tables that reference this table (incoming FKs)
            SELECT DISTINCT
                src.relname AS related_table,
                srcn.nspname AS related_schema
            FROM pg_constraint con
            JOIN pg_class src ON src.oid = con.conrelid
            JOIN pg_namespace srcn ON srcn.oid = src.relnamespace
            JOIN pg_class tgt ON tgt.oid = con.confrelid
            JOIN pg_namespace tgtn ON tgtn.oid = tgt.relnamespace
            WHERE con.contype = 'f'
            AND tgt.relname = %(table_name)s AND tgtn.nspname = %(schema)s

            UNION

            -- Tables that this table references (outgoing FKs)
            SELECT DISTINCT
                tgt.relname AS related_table,
                tgtn.nspname AS related_schema
            FROM pg_constraint con
            JOIN pg_class src ON src.oid = con.conrelid
            JOIN pg_namespace srcn ON srcn.oid = src.relnamespace
            JOIN pg_class tgt ON tgt.oid = con.confrelid
            JOIN pg_namespace tgtn ON tgtn.oid = tgt.relnamespace
            WHERE con.contype = 'f'
            AND src.relname = %(table_name)s AND srcn.nspname = %(schema)s
        )
        SELECT
            tc.relname AS table_name,
            tn.nspname AS table_schema,
            obj_description(tc.oid) AS table_comment,
            {RELATED_TABLE_SIZE} AS size_bytes,
            CASE WHEN tc.reltuples > 0 THEN tc.reltuples::bigint ELSE COALESCE(s.n_live_tup, 0) END AS row_count
        FROM related_tables rt
        JOIN pg_class tc ON tc.relname = rt.related_table
        JOIN pg_namespace tn ON tn.oid = tc.relnamespace AND tn.nspname = rt.related_schema
        LEFT JOIN pg_stat_user_tables s ON s.relid = tc.oid
        WHERE tc.relkind = 'r'
        ORDER BY tc.relname
        """  # noqa: S608 - only constant SQL is interpolated

        try:
            rows = await asyncio.to_thread(
                self._execute_query, query, {"table_name": table_name, "schema": self.schema_name}
            )

            tables = []
            for row in rows:
                table_info = await self._build_table_info(row, self.schema_name)
                tables.append(table_info)

            return tables

        except Exception as e:
            logger.error("Failed to get related tables", table=table_name, error=str(e))
            raise SchemaException(f"Failed to get related tables: {e!s}")

    async def get_schema_metadata(self) -> SchemaMetadata:
        """Get metadata about the entire schema."""
        if not self._initialized:
            await self.initialize()

        query = f"""
        SELECT
            current_database() AS database_name,
            version() AS database_version,
            COUNT(*) AS total_tables,
            SUM({TABLE_SIZE}) AS total_size
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %s
        AND c.relkind = 'r'
        """  # noqa: S608 - only constant SQL is interpolated

        try:
            row = await asyncio.to_thread(self._execute_query_one, query, (self.schema_name,))

            return SchemaMetadata(
                database_name=row["database_name"],
                database_type="postgres",
                version=row["database_version"],
                total_tables=row["total_tables"],
                total_size_bytes=row["total_size"] or 0,
                last_analyzed=datetime.now(),
            )

        except Exception as e:
            logger.error("Failed to get schema metadata", error=str(e))
            raise SchemaException(f"Failed to get schema metadata: {e!s}")

    async def get_table_sample_data(self, table_name: str, limit: int = 5) -> List[Dict[str, Any]]:
        """Get sample data from a table."""
        if not self._initialized:
            await self.initialize()

        query = f"SELECT * FROM {self.schema_name}.{table_name} LIMIT %s"

        try:
            return await asyncio.to_thread(self._execute_query, query, (limit,), schema_read=False)

        except Exception as e:
            logger.error("Failed to get sample data", table=table_name, error=str(e))
            raise SchemaException(f"Failed to get sample data: {e!s}")

    # ── Table detail helpers ───────────────────────────────────────────

    async def _build_table_info(self, row: Dict, schema: str) -> TableInfo:
        """Build TableInfo from database row dict."""
        table_name = row["table_name"]

        # Get columns
        columns = await self._get_table_columns(table_name, schema)

        # Get primary keys
        primary_keys = await self._get_primary_keys(table_name, schema)

        # Get foreign keys
        foreign_keys = await self._get_foreign_keys(table_name, schema)

        # Get indexes
        indexes = await self._get_indexes(table_name, schema)

        return TableInfo(
            name=table_name,
            schema=schema,
            columns=columns,
            primary_keys=primary_keys,
            foreign_keys=foreign_keys,
            indexes=indexes,
            row_count=row["row_count"],
            size_bytes=row["size_bytes"],
            description=row["table_comment"],
            last_updated=datetime.now(),
        )

    async def _get_table_columns(self, table_name: str, schema: str) -> List[Dict[str, Any]]:
        """Get column information for a table."""
        query = f"""
        SELECT
            a.attname AS column_name,
            pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
            CASE WHEN a.attnotnull THEN 'NO' ELSE 'YES' END AS is_nullable,
            {COLUMN_DEFAULT} AS column_default,
            CASE
                WHEN a.atttypid IN (1043, 1042) THEN a.atttypmod - 4
                ELSE NULL
            END AS character_maximum_length,
            CASE
                WHEN a.atttypid = 21 THEN 16
                WHEN a.atttypid = 23 THEN 32
                WHEN a.atttypid = 20 THEN 64
                WHEN a.atttypid = 1700 AND a.atttypmod >= 0 THEN ((a.atttypmod - 4) >> 16) & 65535
                ELSE NULL
            END AS numeric_precision,
            CASE
                WHEN a.atttypid = 1700 AND a.atttypmod >= 0 THEN (a.atttypmod - 4) & 65535
                ELSE NULL
            END AS numeric_scale,
            col_description(c.oid, a.attnum) AS column_comment
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid
        LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
        WHERE c.relname = %s AND n.nspname = %s
        AND a.attnum > 0
        AND NOT a.attisdropped
        ORDER BY a.attnum
        """  # noqa: S608 - only constant SQL is interpolated

        rows = await asyncio.to_thread(self._execute_query, query, (table_name, schema))

        columns = []
        for row in rows:
            columns.append(
                {
                    "name": row["column_name"],
                    "type": row["data_type"],
                    "nullable": row["is_nullable"] == "YES",
                    "default": row["column_default"],
                    "max_length": row["character_maximum_length"],
                    "precision": row["numeric_precision"],
                    "scale": row["numeric_scale"],
                    "description": row["column_comment"],
                }
            )

        return columns

    async def _get_primary_keys(self, table_name: str, schema: str) -> List[str]:
        """Get primary key columns for a table."""
        query = """
        SELECT a.attname AS column_name
        FROM pg_constraint con
        JOIN pg_class c ON c.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS k(attnum, ordinality)
        JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
        WHERE c.relname = %s AND n.nspname = %s
        AND con.contype = 'p'
        ORDER BY k.ordinality
        """

        rows = await asyncio.to_thread(self._execute_query, query, (table_name, schema))

        return [row["column_name"] for row in rows]

    async def _get_foreign_keys(self, table_name: str, schema: str) -> List[Dict[str, Any]]:
        """Get foreign key constraints for a table."""
        query = """
        SELECT
            a.attname AS column_name,
            refc.relname AS referenced_table,
            refa.attname AS referenced_column,
            con.conname AS constraint_name,
            refn.nspname AS referenced_schema
        FROM pg_constraint con
        JOIN pg_class c ON c.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_class refc ON refc.oid = con.confrelid
        JOIN pg_namespace refn ON refn.oid = refc.relnamespace
        CROSS JOIN LATERAL unnest(con.conkey, con.confkey)
            WITH ORDINALITY AS k(attnum, refattnum, ordinality)
        JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
        JOIN pg_attribute refa ON refa.attrelid = con.confrelid AND refa.attnum = k.refattnum
        WHERE c.relname = %s AND n.nspname = %s
        AND con.contype = 'f'
        -- The copies of a foreign key to a partitioned table, as in _get_tables_bulk()
        AND NOT EXISTS (
            SELECT 1
            FROM pg_inherits inh
            JOIN pg_constraint parent_key ON parent_key.confrelid = inh.inhparent
            WHERE inh.inhrelid = con.confrelid
            AND parent_key.conrelid = con.conrelid
            AND parent_key.contype = 'f'
            AND parent_key.conkey = con.conkey
        )
        ORDER BY k.ordinality
        """

        rows = await asyncio.to_thread(self._execute_query, query, (table_name, schema))

        foreign_keys = []
        for row in rows:
            foreign_keys.append(
                {
                    "column": row["column_name"],
                    "ref_table": row["referenced_table"],
                    "ref_column": row["referenced_column"],
                    "constraint_name": row["constraint_name"],
                    "ref_schema": row["referenced_schema"],
                }
            )

        return foreign_keys

    async def _get_indexes(self, table_name: str, schema: str) -> List[Dict[str, Any]]:
        """Get indexes for a table."""
        query = """
        SELECT
            i.relname as index_name,
            array_agg(a.attname ORDER BY c.ordinality) as columns,
            ix.indisunique as is_unique,
            ix.indisprimary as is_primary
        FROM pg_class t
        JOIN pg_index ix ON t.oid = ix.indrelid
        JOIN pg_class i ON i.oid = ix.indexrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        JOIN unnest(ix.indkey) WITH ORDINALITY AS c(attnum, ordinality) ON true
        JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = c.attnum
        WHERE t.relname = %s AND n.nspname = %s
        GROUP BY i.relname, ix.indisunique, ix.indisprimary
        ORDER BY i.relname
        """

        rows = await asyncio.to_thread(self._execute_query, query, (table_name, schema))

        indexes = []
        for row in rows:
            indexes.append(
                {
                    "name": row["index_name"],
                    "columns": row["columns"],
                    "unique": row["is_unique"],
                    "primary": row["is_primary"],
                }
            )

        return indexes

    # ── Query execution ────────────────────────────────────────────────

    async def execute_query(
        self,
        sql: str,
        limit: int | None = DEFAULT_QUERY_ROWS,
        timeout_seconds: int = 30,
    ) -> Dict[str, Any]:
        """Execute a read-only SQL query and return results.

        With a limit, at most ``limit + 1`` rows are read and ``limit`` are returned; the
        rest of the result is not read. ``LIMIT limit + 1`` is appended when the outer
        query has no LIMIT, FETCH or OFFSET; then the query runs on a client cursor. So
        does SQL whose outer LIMIT or FETCH FIRST is a whole number of at most ``limit``
        rows, which bounds the result, and EXPLAIN, whose output is small. Any other SQL
        runs unchanged on a server-side cursor, which PostgreSQL never plans in parallel.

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

        # Validate query is safe
        is_safe, error_message = is_safe_query(sql)
        if not is_safe:
            logger.warning("Unsafe query rejected", sql=sql[:100], reason=error_message)
            raise SecurityException(f"Query rejected: {error_message}")

        # LIMIT limit + 1 lets the database stop early, and shows whether rows were left out
        executed_sql = sql if limit is None else apply_row_limit(sql, limit + 1)
        # A server-side cursor reads no more than it fetches, but never runs in parallel
        server_side = limit is not None and executed_sql == sql and not is_explain(sql)
        if server_side:
            # An outer LIMIT of the SQL's own of at most the cap bounds the result as the
            # appended one would: a client cursor keeps the parallel plans of a top-N query
            own_limit = literal_outer_limit(sql)
            server_side = own_limit is None or own_limit > limit
        # When the query was sent: a cancel at or after the limit is the statement timeout's
        sent: List[float] = []

        def _run_query() -> Dict[str, Any]:
            start_time = time.time()
            conn = self._get_connection()
            try:
                check_as_sent(conn, executed_sql)
                # Each statement has the whole limit: it starts again before the query
                with client_limit(conn, client_timeout(timeout_seconds)) as restart_limit:
                    cursor = conn.cursor()
                    # Set search_path so unqualified table names resolve to our schema
                    cursor.execute(
                        psycopg2_sql.SQL("SET search_path TO {}, public").format(
                            psycopg2_sql.Identifier(self.schema_name)
                        )
                    )
                    restart_limit()
                    cursor.execute(f"SET statement_timeout TO {timeout_seconds * 1000}")
                    # set_session(readonly=True) covers only the transaction it begins; a COMMIT
                    # inside the query would start one that can write, unless this is the default
                    restart_limit()
                    cursor.execute("SET default_transaction_read_only = on")
                    cursor.close()

                    # Execute the actual query
                    restart_limit()
                    sent.append(time.monotonic())
                    rows, columns, truncated = read_rows(
                        conn, executed_sql, limit, server_side=server_side, restart_limit=restart_limit
                    )

                execution_time_ms = round((time.time() - start_time) * 1000, 2)

                return {
                    "results": rows,
                    "columns": columns,
                    "row_count": len(rows),
                    "execution_time_ms": execution_time_ms,
                    "truncated": truncated,
                    "row_limit": limit,
                    "executed_sql": executed_sql,
                }
            finally:
                # Closing rolls the transaction back and ends the session with its settings,
                # and drops a server-side cursor with the rows it did not read
                conn.close()

        try:
            result = await asyncio.to_thread(_run_query)

            logger.info(
                "Query executed successfully",
                row_count=result["row_count"],
                execution_time_ms=result["execution_time_ms"],
            )

            return result

        except SecurityException:
            raise
        except Exception as e:
            logger.error("Query execution failed", error=str(e), sql=sql[:100])
            elapsed = time.monotonic() - sent[0] if sent else None
            # The error can quote the LIMIT added here: the SQL that ran goes with it
            details = {"executed_sql": executed_sql}
            if isinstance(e, ServerNotAnsweringError):
                raise SchemaException(client_timeout_error(timeout_seconds, e.waited_seconds), details) from e
            if is_postgres_statement_timeout(e, elapsed_seconds=elapsed, timeout_seconds=timeout_seconds):
                raise SchemaException(statement_timeout_error(timeout_seconds, str(e)), details) from e
            raise SchemaException(f"Query execution failed: {e!s}", details)
