"""A question that matches no table still gets tables when the schema does not fit (#159).

Without stopwords and short words in the column match, a question can match no table: on
0.2.5 "What is the average hourly rate of the baristas who still work with us?" matched
orders only through "us" inside "status". Above the token budget the schema part of the
prompt then held no table at all. Now it gets the tables that came closest: those that
scored above 0.1, best first, or without any, the tables that other tables reference, the
most referenced first; at most 10, then the tables linked to them. A schema without foreign
keys where no table scored still gets none. What find_relevant_tables() returns does not
change, so neither do the intent plan, the relevant tables of the result or the suggestions,
and a schema that fits is sent whole as before.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from test_schema_context_whole_schema import _coffee_chain, _manager, _table, _tables_in
from test_schema_filters_index import CapturingProvider, ShopRepository, WordEmbeddings
from test_schema_selection_fk_fill import (
    BUDGET,
    NO_FILL,
    PG,
    _DictCache,
    _orders_with_a_key_to_customers_in,
    _shop,
    _unrelated,
)

from nlp2sql.config.settings import settings
from nlp2sql.schema import manager as manager_module
from nlp2sql.services.query_service import QueryGenerationService

# employees scores 0.11 through hourly_rate, the only table above 0.1; none reaches 0.2
BARISTAS = "What is the average hourly rate of the baristas who still work with us?"
# No word of it is in a table or column name
NOTHING = "xyzzy plugh"
# The 40 unrelated tables score 0.125 each through "unrelated"
UNRELATED = "unrelated during night shift"
# Referenced by the most tables of _shop(), most first
MOST_REFERENCED = ["products", "orders", "stores", "customers", "employees", "product_categories"]


@pytest.fixture
def warning(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    logger = MagicMock()
    monkeypatch.setattr(manager_module, "logger", logger)
    return logger.warning


def _tables_of_the_fallback_warnings(warning: MagicMock) -> list[list[str]]:
    return [call.kwargs["tables"] for call in warning.call_args_list if "closest" in call.args[0]]


# ── The tables that came closest ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_table_that_came_closest_is_sent_with_the_tables_linked_to_it(warning: MagicMock) -> None:
    manager = _manager(_shop())

    sent = _tables_in(await manager.get_optimal_schema_context(BARISTAS, PG, max_tokens=BUDGET))

    # stores, which employees references, then orders, which references employees
    assert sent == ["employees", "stores", "orders"]
    assert await manager.find_relevant_tables(BARISTAS, PG) == []
    assert _tables_of_the_fallback_warnings(warning) == [["employees"]]


@pytest.mark.asyncio
async def test_the_tables_that_came_closest_come_best_first() -> None:
    """bank_fees scores 0.11 through tax_rate and card_fees 0.16 through fx_rate: none reaches 0.2."""
    tables = [
        _table(
            "bank_fees",
            [
                ("bank_fee_id", "integer"),
                ("account_no", "text"),
                ("branch", "text"),
                ("fee_type", "text"),
                ("tax_rate", "numeric(5,4)"),
                ("posted_on", "date"),
                ("memo", "text"),
            ],
        ),
        _table(
            "card_fees",
            [
                ("card_fee_id", "integer"),
                ("card_brand", "text"),
                ("fee_type", "text"),
                ("fx_rate", "numeric(8,6)"),
                ("posted_on", "date"),
            ],
        ),
        *_unrelated(30),
    ]
    manager = _manager(tables)

    sent = _tables_in(await manager.get_optimal_schema_context("plugh rate", PG, max_tokens=200))

    assert sent == ["card_fees", "bank_fees"]


@pytest.mark.asyncio
async def test_without_a_close_table_the_most_referenced_tables_are_sent() -> None:
    manager = _manager(_shop())

    sent = _tables_in(await manager.get_optimal_schema_context(NOTHING, PG, max_tokens=BUDGET))

    assert sent[: len(MOST_REFERENCED)] == MOST_REFERENCED
    assert "order_items" in sent


@pytest.mark.asyncio
async def test_a_table_that_references_itself_does_not_count_as_referenced() -> None:
    """employees references itself through manager_id; only orders references stores."""
    tables = [
        _table(
            "employees",
            [("employee_id", "integer"), ("manager_id", "integer")],
            (("manager_id", "employees", "employee_id"),),
        ),
        _table("orders", [("order_id", "integer"), ("store_id", "integer")], (("store_id", "stores", "store_id"),)),
        _table("stores", [("store_id", "integer"), ("city", "text")]),
        *_unrelated(30),
    ]
    manager = _manager(tables)

    sent = _tables_in(await manager.get_optimal_schema_context(NOTHING, PG, max_tokens=200))

    assert sent == ["stores", "orders"]


@pytest.mark.asyncio
async def test_a_key_to_a_table_of_another_schema_does_not_count() -> None:
    """orders references crm.customers, not the customers table of this schema."""
    manager = _manager(_orders_with_a_key_to_customers_in("crm"))

    sent = _tables_in(await manager.get_optimal_schema_context(NOTHING, PG, max_tokens=200))

    assert sent == ["orders", "order_items"]


@pytest.mark.asyncio
async def test_at_most_ten_tables_are_sent_in_place_of_the_relevant_ones() -> None:
    manager = _manager(_shop())
    manager.max_schema_tables = NO_FILL

    sent = _tables_in(await manager.get_optimal_schema_context(UNRELATED, PG, max_tokens=BUDGET))

    assert sent == [f"zz_unrelated_{number:02d}" for number in range(10)]


@pytest.mark.asyncio
async def test_a_schema_without_foreign_keys_gets_no_table_by_name_alone() -> None:
    """Tables picked by name would invite SQL that runs on the wrong tables (Redshift loads no foreign keys)."""
    manager = _manager(_shop(with_foreign_keys=False))

    assert _tables_in(await manager.get_optimal_schema_context(NOTHING, PG, max_tokens=BUDGET)) == []
    assert _tables_in(await manager.get_optimal_schema_context(BARISTAS, PG, max_tokens=BUDGET)) == ["employees"]


# ── Only the schema context changes ────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_relevant_tables_the_intent_plan_and_the_suggestions_do_not_change(
    monkeypatch: pytest.MonkeyPatch, isolated_caches: Path
) -> None:
    monkeypatch.setattr(settings, "max_schema_tokens", BUDGET)
    service = QueryGenerationService(
        ai_provider=CapturingProvider(), schema_repository=ShopRepository(_shop()), embedding_provider=WordEmbeddings()
    )
    await service.initialize(PG)

    result = await service.generate_sql(BARISTAS, PG)

    context = service.ai_provider.contexts[-1]
    plan = context.metadata["sql_intent_plan"]
    assert _tables_in(context.schema_context)[0] == "employees"
    assert result["metadata"]["relevant_tables"] == []
    assert plan["fact_table"] is None
    assert plan["supporting_tables"] == []
    assert await service.schema_manager.find_relevant_tables(BARISTAS, PG) == []
    assert await service.get_query_suggestions(BARISTAS, PG) == []


@pytest.mark.asyncio
async def test_a_schema_that_fits_is_sent_whole_by_name(warning: MagicMock) -> None:
    """No table scores 0.2, so none comes first, and the fallback does not change that."""
    tables = _coffee_chain()
    manager = _manager(tables)

    sent = _tables_in(await manager.get_optimal_schema_context(BARISTAS, PG))

    assert sent == sorted(table.name for table in tables)
    assert _tables_of_the_fallback_warnings(warning) == []


# ── Caches ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("max_examples", [5, 3])
async def test_a_cached_selection_gets_the_same_tables_as_a_new_one(max_examples: int) -> None:
    """generate_sql() asks find_relevant_tables() for max_examples * 2 tables first."""
    expected = await _manager(_shop()).get_optimal_schema_context(BARISTAS, PG, max_tokens=BUDGET)

    warm = _manager(_shop())
    await warm.find_relevant_tables(BARISTAS, PG, max_examples * 2)
    first = await warm.get_optimal_schema_context(BARISTAS, PG, max_tokens=BUDGET)
    again = await warm.get_optimal_schema_context(BARISTAS, PG, max_tokens=BUDGET)

    assert first == again == expected
    assert _tables_in(expected)[0] == "employees"


@pytest.mark.asyncio
async def test_a_manager_sharing_the_cache_port_gets_the_same_tables() -> None:
    cache = _DictCache()
    contexts = []
    for _ in range(2):
        manager = _manager(_shop())
        manager.cache, manager.cache_enabled = cache, True
        contexts.append(await manager.get_optimal_schema_context(BARISTAS, PG, max_tokens=BUDGET))
        # Only the tables found stay in the cache port, as when the context expired first
        for key in [key for key in cache.entries if key.startswith("schema_context:")]:
            del cache.entries[key]

    assert contexts[0] == contexts[1]
    assert _tables_in(contexts[0])[0] == "employees"


@pytest.mark.asyncio
async def test_tables_found_before_that_are_all_gone_are_found_again() -> None:
    """The cache port can hold tables found before they were dropped, or left out by schema filters."""
    cache = _DictCache()
    contexts = []
    for _ in range(2):
        manager = _manager(_shop())
        manager.cache, manager.cache_enabled = cache, True
        contexts.append(await manager.get_optimal_schema_context(BARISTAS, PG, max_tokens=BUDGET))
        for key in list(cache.entries):
            if key.startswith("schema_context:"):
                del cache.entries[key]
            elif key.startswith("relevant_tables:"):
                cache.entries[key] = [("dropped_table", 0.9)]

    assert contexts[0] == contexts[1]
    assert _tables_in(contexts[1])[0] == "employees"
