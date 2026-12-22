"""The foreign keys the PostgreSQL repository reads bring in the tables a join needs (#159).

When the schema does not fit in the token budget, the tables chosen by relevance get the
tables one foreign key away from them, read from the catalog with the rest of the schema.
The e-commerce schema of testdb is read as it is, kept to its own tables by schema filters
(other tests may add tables to it), with a budget too small for all of them. Nothing is
written to the database, and no model is called: there are no embeddings.

A key to a table of another schema, or to a partitioned table, links no table of the schema
read. Those tables are created in a transaction that is rolled back, so nothing is left on
the server and no other test sees them.
"""

import functools
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg2
import pytest
from psycopg2.extensions import connection
from psycopg2.extras import RealDictCursor

from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.core.entities import DatabaseType
from nlp2sql.ports.schema_repository import SchemaRepositoryPort, TableInfo
from nlp2sql.ports.schema_strategy import SchemaContext
from nlp2sql.schema.analyzer import RELEVANCE_THRESHOLD
from nlp2sql.schema.manager import SchemaManager

pytestmark = pytest.mark.integration

ECOMMERCE_TABLES = [
    "categories",
    "daily_channel_metrics",
    "marketing_channels",
    "order_items",
    "orders",
    "products",
    "reviews",
    "stores",
    "users",
]
QUESTION = "How many orders were placed in each store?"
# Room for the chosen tables and the three linked to them, not for the nine
BUDGET = 800
NO_FILL = 10


async def check_the_linked_tables(repository: SchemaRepositoryPort, database_type: DatabaseType) -> None:
    def manager() -> SchemaManager:
        schema_manager = SchemaManager(
            repository=repository, embedding_provider=None, schema_filters={"include_tables": ECOMMERCE_TABLES}
        )
        schema_manager.cache_enabled = False
        return schema_manager

    filled = manager()
    tables = {table.name: table for table in await filled.get_tables()}
    assert sorted(tables) == ECOMMERCE_TABLES
    assert {key["ref_schema"] for table in tables.values() for key in table.foreign_keys} == {
        next(iter(tables.values())).schema
    }, "every key names the schema of the table it references, the schema read"
    chosen = [name for name, _ in await filled.find_relevant_tables(QUESTION, database_type)]

    context = await filled.get_optimal_schema_context(QUESTION, database_type, BUDGET)

    sent = [line.removeprefix("Table: ") for line in context.splitlines() if line.startswith("Table: ")]
    assert {"orders", "stores"} <= set(chosen)
    assert "order_items" not in chosen
    assert sent[: len(chosen)] == chosen
    assert "order_items" in sent[len(chosen) :], "named after orders, which it references"
    for name in sent[len(chosen) :]:
        references = {foreign_key["ref_table"] for foreign_key in tables[name].foreign_keys}
        referenced_by = {
            table.name for table in tables.values() if name in {key["ref_table"] for key in table.foreign_keys}
        }
        assert (references | referenced_by) & set(chosen), f"{name} is linked to no chosen table"
    assert len(context) // 4 <= BUDGET

    without_fill = manager()
    without_fill.max_schema_tables = NO_FILL
    context = await without_fill.get_optimal_schema_context(QUESTION, database_type, BUDGET)

    assert [line.removeprefix("Table: ") for line in context.splitlines() if line.startswith("Table: ")] == chosen


@pytest.mark.asyncio
async def test_the_tables_linked_to_the_chosen_ones_are_read_from_the_catalog(
    postgres_available: str, isolated_caches: Path
) -> None:
    await check_the_linked_tables(PostgreSQLRepository(postgres_available), DatabaseType.POSTGRES)


def _run_on(conn: connection, query: str, params: Any = None) -> list[dict[str, Any]]:  # noqa: ANN401 - psycopg2's
    with conn.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(query, params)
        return [dict(row) for row in cursor.fetchall()]


@pytest.fixture
def sales_and_crm(postgres_available: str) -> Iterator[tuple[connection, str, str]]:
    """A schema whose invoices reference the customers of another, in a transaction rolled back after the test.

    Both schemas have a customers table. invoices is partitioned, so PostgreSQL copies the
    key of invoice_lines to it for each of its partitions, under another name.
    """
    suffix = uuid.uuid4().hex[:8]
    sales, crm = f"it159_sales_{suffix}", f"it159_crm_{suffix}"
    conn = psycopg2.connect(postgres_available)
    try:
        with conn.cursor() as cursor:
            for statement in (
                "SET LOCAL lock_timeout = '5s'",
                f"CREATE SCHEMA {sales}",
                f"CREATE SCHEMA {crm}",
                f"CREATE TABLE {crm}.customers (customer_id integer PRIMARY KEY, email text)",
                f"CREATE TABLE {sales}.customers (customer_id integer PRIMARY KEY, legacy_code text)",
                f"CREATE TABLE {sales}.invoices (invoice_id integer, region text,"
                f" customer_id integer REFERENCES {crm}.customers (customer_id),"
                " PRIMARY KEY (invoice_id, region)) PARTITION BY LIST (region)",
                f"CREATE TABLE {sales}.invoices_eu PARTITION OF {sales}.invoices FOR VALUES IN ('eu')",
                f"CREATE TABLE {sales}.invoices_us PARTITION OF {sales}.invoices FOR VALUES IN ('us')",
                f"CREATE TABLE {sales}.invoice_lines (invoice_line_id integer PRIMARY KEY, invoice_id integer,"
                f" region text, FOREIGN KEY (invoice_id, region) REFERENCES {sales}.invoices (invoice_id, region))",
            ):
                cursor.execute(statement)
        yield conn, sales, crm
    finally:
        conn.rollback()
        conn.close()


@pytest.mark.asyncio
async def test_a_key_to_another_schema_or_to_a_partitioned_table_links_no_table_of_this_one(
    monkeypatch: pytest.MonkeyPatch,
    postgres_available: str,
    isolated_caches: Path,
    sales_and_crm: tuple[connection, str, str],
) -> None:
    conn, sales, crm = sales_and_crm
    repository = PostgreSQLRepository(postgres_available, sales)
    # The repository's own queries, on the connection whose transaction holds the tables
    monkeypatch.setattr(repository, "_execute_query", functools.partial(_run_on, conn))

    tables = {table.name: table for table in await repository.get_tables()}

    # The partitions of invoices are listed in its place
    keys = {
        name: {(key["ref_schema"], key["ref_table"]) for key in table.foreign_keys} for name, table in tables.items()
    }
    assert keys == {
        "customers": set(),
        "invoice_lines": {(sales, "invoices")},
        "invoices_eu": {(crm, "customers")},
        "invoices_us": {(crm, "customers")},
    }
    assert (await repository.get_table_info("invoice_lines")).foreign_keys == tables["invoice_lines"].foreign_keys
    chosen = ["invoice_lines", "invoices_eu"]
    assert _with_the_linked_tables(repository, tables, chosen) == chosen, (
        "neither a partition of invoices nor the customers of this schema"
    )


def _with_the_linked_tables(
    repository: SchemaRepositoryPort, tables: dict[str, TableInfo], chosen: list[str]
) -> list[str]:
    """The chosen tables, then the tables the foreign-key fill adds to them."""
    manager = SchemaManager(repository=repository, embedding_provider=None)
    context = SchemaContext(query="", max_tokens=8000, database_type=DatabaseType.POSTGRES.value)
    selected = [
        {**manager._table_info_to_dict(tables[name]), "relevance_score": RELEVANCE_THRESHOLD} for name in chosen
    ]
    return [table["name"] for table in manager._with_linked_tables(context, selected, tables)]
