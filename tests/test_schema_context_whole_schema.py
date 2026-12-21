"""A schema that fits in the token budget reaches the model whole.

Regression for issue #120. On a database with eight tables, "What was the total revenue
from completed orders?" produced a prompt with the table orders alone: the amounts are in
order_items, which shares no word with the question, so its relevance score was too low.
The model answered with NULL AS revenue. Relevance may only decide what to leave out when
the schema does not fit.
"""

import re
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from nlp2sql.core.entities import DatabaseType
from nlp2sql.ports.schema_repository import TableInfo
from nlp2sql.ports.schema_strategy import SchemaContext
from nlp2sql.schema.analyzer import SchemaAnalyzer
from nlp2sql.schema.manager import SchemaManager

REVENUE_QUESTION = "What was the total revenue from completed orders in November 2026?"


def _table(name: str, columns: list[tuple[str, str]], references: tuple[tuple[str, str, str], ...] = ()) -> TableInfo:
    return TableInfo(
        name=name,
        schema="public",
        columns=[{"name": column, "type": type_, "nullable": False} for column, type_ in columns],
        primary_keys=[columns[0][0]],
        foreign_keys=[{"column": c, "ref_table": t, "ref_column": rc} for c, t, rc in references],
        indexes=[],
    )


def _coffee_chain() -> list[TableInfo]:
    """The eight tables of the database where the bug was found, with their real columns."""
    return [
        _table(
            "stores",
            [("store_id", "integer"), ("name", "text"), ("city", "text"), ("country", "text"), ("opened_on", "date")],
        ),
        _table(
            "employees",
            [
                ("employee_id", "integer"),
                ("store_id", "integer"),
                ("full_name", "text"),
                ("role", "text"),
                ("hired_on", "date"),
                ("left_on", "date"),
                ("hourly_rate", "numeric(6,2)"),
            ],
            (("store_id", "stores", "store_id"),),
        ),
        _table("product_categories", [("category_id", "integer"), ("name", "text")]),
        _table(
            "products",
            [
                ("product_id", "integer"),
                ("category_id", "integer"),
                ("name", "text"),
                ("price", "numeric(6,2)"),
                ("unit_cost", "numeric(6,2)"),
                ("launched_on", "date"),
                ("discontinued_on", "date"),
            ],
            (("category_id", "product_categories", "category_id"),),
        ),
        _table(
            "customers",
            [
                ("customer_id", "integer"),
                ("full_name", "text"),
                ("email", "text"),
                ("city", "text"),
                ("signup_date", "date"),
                ("loyalty_tier", "text"),
            ],
        ),
        _table(
            "orders",
            [
                ("order_id", "integer"),
                ("store_id", "integer"),
                ("customer_id", "integer"),
                ("employee_id", "integer"),
                ("ordered_at", "timestamp without time zone"),
                ("channel", "text"),
                ("status", "text"),
                ("payment_method", "text"),
            ],
            (
                ("store_id", "stores", "store_id"),
                ("customer_id", "customers", "customer_id"),
                ("employee_id", "employees", "employee_id"),
            ),
        ),
        _table(
            "order_items",
            [
                ("order_item_id", "integer"),
                ("order_id", "integer"),
                ("product_id", "integer"),
                ("quantity", "integer"),
                ("unit_price", "numeric(6,2)"),
                ("line_total", "numeric(8,2)"),
            ],
            (("order_id", "orders", "order_id"), ("product_id", "products", "product_id")),
        ),
        _table(
            "reviews",
            [
                ("review_id", "integer"),
                ("customer_id", "integer"),
                ("store_id", "integer"),
                ("rating", "smallint"),
                ("comment", "text"),
                ("created_at", "timestamp without time zone"),
            ],
            (("customer_id", "customers", "customer_id"), ("store_id", "stores", "store_id")),
        ),
    ]


def _manager(
    tables: list[TableInfo],
    relevant: list[str] | None = None,
    schema_filters: dict[str, list[str]] | None = None,
) -> SchemaManager:
    """A manager with the real analyzer and no embeddings, as in the default install.

    With ``relevant``, the relevance step is replaced by that list, so a test does not
    depend on how the scorer ranks the tables.
    """
    repository = MagicMock()
    repository.get_tables = AsyncMock(return_value=tables)

    embedding_manager = MagicMock()
    embedding_manager.search_similar_with_embedding = AsyncMock(return_value=([], np.array([])))
    embedding_manager.get_table_embeddings = AsyncMock(return_value={})

    manager = SchemaManager(
        repository=repository,
        embedding_manager=embedding_manager,
        analyzer=SchemaAnalyzer(),
        schema_filters=schema_filters,
    )
    if relevant is not None:
        manager._find_relevant_tables = AsyncMock(return_value=[(name, 0.9) for name in relevant])
    return manager


def _tables_in(context: str) -> list[str]:
    return re.findall(r"^Table: (\w+)", context, re.MULTILINE)


@pytest.mark.asyncio
async def test_the_question_of_the_report_gets_the_whole_schema() -> None:
    """Nothing replaced: the scorer of the default install, as in the report."""
    manager = _manager(_coffee_chain())

    context = await manager.get_optimal_schema_context(REVENUE_QUESTION, DatabaseType.POSTGRES)

    sent = _tables_in(context)
    assert "order_items" in sent
    assert sorted(sent) == sorted(table.name for table in _coffee_chain())


@pytest.mark.asyncio
async def test_a_table_that_is_not_relevant_is_sent_when_the_schema_fits() -> None:
    manager = _manager(_coffee_chain(), relevant=["orders"])

    context = await manager.get_optimal_schema_context(REVENUE_QUESTION, DatabaseType.POSTGRES)

    sent = _tables_in(context)
    assert sent[0] == "orders", "the relevant table comes first"
    assert sorted(sent) == sorted(table.name for table in _coffee_chain())


@pytest.mark.asyncio
async def test_a_schema_that_does_not_fit_keeps_only_the_relevant_tables() -> None:
    manager = _manager(_coffee_chain(), relevant=["orders"])
    # Without the tables linked to them by a foreign key (tests/test_schema_selection_fk_fill.py)
    manager.max_schema_tables = 10

    # Room for the table orders, not for the eight
    context = await manager.get_optimal_schema_context(REVENUE_QUESTION, DatabaseType.POSTGRES, max_tokens=300)

    assert _tables_in(context) == ["orders"]


@pytest.mark.asyncio
async def test_a_table_excluded_by_the_schema_filters_stays_out() -> None:
    manager = _manager(_coffee_chain(), relevant=["orders"], schema_filters={"exclude_tables": ["reviews"]})

    context = await manager.get_optimal_schema_context(REVENUE_QUESTION, DatabaseType.POSTGRES)

    sent = _tables_in(context)
    assert "reviews" not in sent
    assert len(sent) == len(_coffee_chain()) - 1


@pytest.mark.asyncio
async def test_a_schema_with_too_many_tables_to_fit_is_not_measured() -> None:
    tables = [_table(f"t{number}", [("id", "integer")]) for number in range(900)]
    manager = _manager(tables, relevant=["t7"])
    manager.analyzer.fits_token_budget = MagicMock(wraps=manager.analyzer.fits_token_budget)

    context = await manager.get_optimal_schema_context("How many rows are in t7?", DatabaseType.POSTGRES)

    manager.analyzer.fits_token_budget.assert_not_called()
    assert _tables_in(context) == ["t7"]


def test_fits_token_budget_counts_every_table() -> None:
    analyzer = SchemaAnalyzer()
    tables = [
        {"name": table.name, "columns": table.columns, "foreign_keys": table.foreign_keys} for table in _coffee_chain()
    ]

    def context(max_tokens: int) -> SchemaContext:
        return SchemaContext(query="q", max_tokens=max_tokens, database_type="postgres")

    assert analyzer.fits_token_budget(context(8000), tables)
    assert not analyzer.fits_token_budget(context(300), tables)
    assert analyzer.fits_token_budget(context(300), tables[:1])
