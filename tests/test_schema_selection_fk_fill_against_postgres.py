"""The foreign keys the PostgreSQL repository reads bring in the tables a join needs (#159).

When the schema does not fit in the token budget, the tables chosen by relevance get the
tables one foreign key away from them, read from the catalog with the rest of the schema.
The e-commerce schema of testdb is read as it is, kept to its own tables by schema filters
(other tests may add tables to it), with a budget too small for all of them. Nothing is
written to the database, and no model is called: there are no embeddings.
"""

from pathlib import Path

import pytest

from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.core.entities import DatabaseType
from nlp2sql.ports.schema_repository import SchemaRepositoryPort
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
