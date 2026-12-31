"""The cached table list equals the one read from the database, table by table, on every server.

The tables read hold the types of each driver. Besides those of the docker databases, a
PostgreSQL schema of the test's own has a default, a comment and a key of each kind.
"""

import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg2
import pytest
from psycopg2 import sql

from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.ports.schema_repository import TableInfo

pytestmark = pytest.mark.integration

TABLES = """
CREATE TABLE stores (id serial PRIMARY KEY, opened date DEFAULT '2026-01-02', city text DEFAULT 'café');
CREATE TABLE sales (
    store_id integer REFERENCES stores (id),
    day date,
    total numeric(10, 2) DEFAULT 1.5,
    tags text[] DEFAULT '{}',
    at timestamptz DEFAULT now(),
    PRIMARY KEY (store_id, day)
);
CREATE INDEX sales_total ON sales (total, day);
COMMENT ON TABLE sales IS 'Sales "by" day';
COMMENT ON COLUMN sales.total IS 'In euros: €';
"""


def _assert_equal(read: list[TableInfo], cached: list[TableInfo] | None) -> None:
    assert read
    assert cached is not None
    assert [table.name for table in cached] == [table.name for table in read]
    for table, copy in zip(read, cached, strict=True):
        assert copy == table
        # Equal, and of the same types: 1 == True == Decimal(1)
        assert repr(copy) == repr(table)


@pytest.fixture
def own_schema(postgres_available: str) -> Iterator[str]:
    name = f"it027_{uuid.uuid4().hex[:8]}"
    conn = psycopg2.connect(postgres_available)
    conn.autocommit = True
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
            cursor.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(name)))
            cursor.execute(TABLES)
        yield name
    finally:
        with conn.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(name)))
        conn.close()


@pytest.mark.usefixtures("isolated_caches")
@pytest.mark.asyncio
async def test_postgres(postgres_available: str, own_schema: str) -> None:
    for schema in ("public", own_schema):
        read = await PostgreSQLRepository(postgres_available, schema).get_tables()

        _assert_equal(read, PostgreSQLRepository(postgres_available, schema)._load_tables_from_cache(schema))


@pytest.mark.asyncio
async def test_mysql_and_mariadb(mysql_available: str, isolated_caches: Path) -> None:
    from nlp2sql.adapters.mysql_repository import MySQLRepository

    read = await MySQLRepository(mysql_available).get_tables()

    [file] = isolated_caches.rglob("tables_cache_*.json")
    schema = file.stem.removeprefix("tables_cache_")
    _assert_equal(read, MySQLRepository(mysql_available)._load_tables_from_cache(schema))
