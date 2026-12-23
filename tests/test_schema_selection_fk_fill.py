"""A schema that does not fit gets the tables linked to the selected ones by a foreign key (#159).

Above NLP2SQL_MAX_SCHEMA_TOKENS the schema context kept at most 10 tables that scored at
least 0.2 and never read a foreign key. A join often needs a table that no word of the
question names: order_items links orders to products and holds the revenue, so 10 tables
that matched by accident outranked it, and with 100 to 10,000 extra tables the prompt of
every revenue question lacked it while using a tenth of the token budget. Now the tables one
foreign key away from the selected ones fill the context up to NLP2SQL_MAX_SCHEMA_TABLES
tables (20 by default), within the token budget: first the tables a selected table
references, then those named after a selected table, then those linked to more selected
tables, then by name. A schema that fits whole is sent as before.
"""

import dataclasses
import hashlib
from datetime import timedelta

import pytest
from pydantic import ValidationError
from test_schema_context_whole_schema import _coffee_chain, _manager, _table, _tables_in

from nlp2sql.config.settings import Settings, settings
from nlp2sql.core.entities import DatabaseType
from nlp2sql.ports.cache import CachePort
from nlp2sql.ports.schema_repository import TableInfo
from nlp2sql.ports.schema_strategy import SchemaContext
from nlp2sql.schema.analyzer import RELEVANCE_THRESHOLD

PG = DatabaseType.POSTGRES
# Room for about 30 of the tables below, not for the 68
BUDGET = 2000
REVENUE_BY_STORE = "revenue from completed orders by store"
SELECTED = ["orders", "products"]
# The default of NLP2SQL_MAX_SCHEMA_TABLES, and the value that turns the fill off
DEFAULT_LIMIT = 20
NO_FILL = 10

_COLUMNS = [("id", "bigint"), ("label", "text"), ("amount", "numeric(10,2)"), ("noted_at", "timestamp")]
# Children of orders or products, with the foreign key columns of order_items. inventory_moves
# references both, as order_items does, and its name comes first
_CHILDREN = [
    "audit_trail",
    "basket_snapshots",
    "click_events",
    "delivery_slots",
    "export_rows",
    "fraud_flags",
    "gift_wraps",
    "handling_notes",
    "inventory_moves",
    "journal_lines",
    "kpi_rollups",
    "loyalty_points",
    "margin_cache",
    "notification_log",
    "outbox_messages",
    "packing_lists",
    "quality_checks",
    "refund_requests",
    "shipment_legs",
    "tax_lines",
]


def _shop(with_foreign_keys: bool = True) -> list[TableInfo]:
    """The eight tables of the coffee chain, 20 children of orders or products and 40 unrelated tables.

    In name order, as the PostgreSQL repository lists them.
    """
    tables = list(_coffee_chain())
    for number, name in enumerate(_CHILDREN):
        if name == "inventory_moves":
            references = (("order_id", "orders", "order_id"), ("product_id", "products", "product_id"))
        elif number % 2 == 0:
            references = (("order_id", "orders", "order_id"),)
        else:
            references = (("product_id", "products", "product_id"),)
        tables.append(_table(name, _COLUMNS + [(column, "integer") for column, _, _ in references], references))
    tables.extend(_table(f"zz_unrelated_{number:02d}", _COLUMNS) for number in range(40))
    if not with_foreign_keys:
        tables = [dataclasses.replace(table, foreign_keys=[]) for table in tables]
    return sorted(tables, key=lambda table: table.name)


def _context(budget: int) -> SchemaContext:
    return SchemaContext(query=REVENUE_BY_STORE, max_tokens=budget, database_type=PG.value)


def _sent_in_full(context: str) -> bool:
    """No table compressed to one line, as build_context() does when one does not fit."""
    lines = [line for line in context.split("\n\n")[1:] if line]
    return all(line.startswith("Table: ") for line in lines)


class _DictCache(CachePort):
    def __init__(self) -> None:
        self.entries: dict[str, object] = {}

    async def get(self, key: str) -> object | None:
        return self.entries.get(key)

    async def set(self, key: str, value: object, ttl: timedelta | None = None) -> None:
        self.entries[key] = value

    async def delete(self, key: str) -> bool:
        return self.entries.pop(key, None) is not None

    async def exists(self, key: str) -> bool:
        return key in self.entries

    async def clear(self) -> None:
        self.entries.clear()

    async def get_stats(self) -> dict[str, object]:
        return {"entries": len(self.entries)}


# ── The fill ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_link_table_and_the_parents_of_the_selected_tables_are_added() -> None:
    manager = _manager(_shop(), relevant=SELECTED)

    sent = _tables_in(await manager.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=BUDGET))

    assert sent[:2] == SELECTED, "the selected tables come first"
    # The tables that orders and products reference, product_categories first because it is
    # named after products, then the link table named after orders
    assert sent[2:7] == ["product_categories", "customers", "employees", "stores", "order_items"]
    assert len(sent) == manager.max_schema_tables == DEFAULT_LIMIT


@pytest.mark.asyncio
async def test_a_child_named_after_a_selected_table_comes_before_one_that_sorts_first() -> None:
    """inventory_moves links orders and products as order_items does, and sorts first by name."""
    manager = _manager(_shop(), relevant=SELECTED)

    sent = _tables_in(await manager.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=BUDGET))

    assert sent.index("order_items") < sent.index("inventory_moves")


def _unrelated(count: int) -> list[TableInfo]:
    """Small tables that no question here names, so that the schema does not fit in 200 or 300 tokens."""
    return [_table(f"zz_unrelated_{number:02d}", [("id", "bigint"), ("label", "text")]) for number in range(count)]


@pytest.mark.asyncio
async def test_a_table_linked_to_two_selected_tables_comes_before_one_linked_to_one() -> None:
    """zone_moves references orders and products, audit_log orders only, and sorts first by name."""
    tables = [
        _table("orders", [("order_id", "integer"), ("total", "numeric(10,2)")]),
        _table("products", [("product_id", "integer"), ("name", "text")]),
        _table(
            "audit_log", [("audit_log_id", "integer"), ("order_id", "integer")], (("order_id", "orders", "order_id"),)
        ),
        _table(
            "zone_moves",
            [("zone_move_id", "integer"), ("order_id", "integer"), ("product_id", "integer")],
            (("order_id", "orders", "order_id"), ("product_id", "products", "product_id")),
        ),
        *_unrelated(30),
    ]
    manager = _manager(tables, relevant=SELECTED)

    sent = _tables_in(await manager.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=300))

    assert sent == [*SELECTED, "zone_moves", "audit_log"]


@pytest.mark.asyncio
async def test_a_child_of_a_table_whose_plural_ends_in_es() -> None:
    """The singular of invoices is not what _normalize_word() gives (invoic)."""
    tables = [
        _table("customers", [("customer_id", "integer"), ("name", "text")]),
        _table(
            "audit_entries",
            [("audit_entry_id", "integer"), ("invoice_id", "integer"), ("note", "text")],
            (("invoice_id", "invoices", "invoice_id"),),
        ),
        _table(
            "invoice_lines",
            [("invoice_line_id", "integer"), ("invoice_id", "integer"), ("line_total", "numeric(8,2)")],
            (("invoice_id", "invoices", "invoice_id"),),
        ),
        _table(
            "invoices",
            [("invoice_id", "integer"), ("customer_id", "integer"), ("issued_on", "date")],
            (("customer_id", "customers", "customer_id"),),
        ),
    ]
    manager = _manager(tables, relevant=["invoices"])

    # Room for invoices, customers and one of the two children, which take about the same room
    sent = _tables_in(await manager.get_optimal_schema_context("Total invoiced", PG, max_tokens=160))

    assert sent == ["invoices", "customers", "invoice_lines"]


@pytest.mark.asyncio
async def test_the_question_of_the_report_gets_order_items_without_naming_it() -> None:
    """Nothing replaced: the scorer of the default install, with no embeddings."""
    manager = _manager(_shop())

    sent = _tables_in(await manager.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=BUDGET))

    assert "order_items" not in dict(await manager.find_relevant_tables(REVENUE_BY_STORE, PG))
    assert {"orders", "stores", "order_items"} <= set(sent)


# ── Limits ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_table_that_does_not_fit_is_skipped_and_no_selected_table_is_compressed() -> None:
    wide = [(f"measure_{number:03d}", "numeric(12,4)") for number in range(80)]
    tables = [
        _table("big_parent", [("big_parent_id", "integer"), *wide]),
        _table(
            "orders",
            [("order_id", "integer"), ("big_parent_id", "integer"), ("small_parent_id", "integer")],
            (("big_parent_id", "big_parent", "big_parent_id"), ("small_parent_id", "small_parent", "small_parent_id")),
        ),
        _table("small_parent", [("small_parent_id", "integer")]),
    ]
    manager = _manager(tables, relevant=["orders"])

    budget = 150
    context = await manager.get_optimal_schema_context("How many orders?", PG, max_tokens=budget)

    assert _tables_in(context) == ["orders", "small_parent"], "big_parent ranks first by name and does not fit"
    assert _sent_in_full(context)
    assert len(context) // 4 <= budget


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [400, 700, 1000, BUDGET])
async def test_the_fill_stays_within_the_token_budget_and_the_table_limit(budget: int) -> None:
    manager = _manager(_shop(), relevant=SELECTED)

    context = await manager.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=budget)

    sent = _tables_in(context)
    tables = {table.name: manager._table_info_to_dict(table) for table in _shop()}
    # The count build_context() makes, which the fill keeps within the budget
    estimate = 10 + sum(manager.analyzer.table_tokens(_context(budget), tables[name]) for name in sent)
    assert len(SELECTED) < len(sent) <= manager.max_schema_tables
    assert estimate <= budget
    assert len(context) // 4 <= budget
    assert _sent_in_full(context)


@pytest.mark.asyncio
async def test_ten_tables_turn_the_fill_off() -> None:
    manager = _manager(_shop(), relevant=SELECTED)
    filled = _tables_in(await manager.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=BUDGET))

    manager = _manager(_shop(), relevant=SELECTED)
    manager.max_schema_tables = NO_FILL
    context = await manager.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=BUDGET)

    assert len(filled) == DEFAULT_LIMIT
    assert _tables_in(context) == SELECTED


@pytest.mark.asyncio
async def test_a_schema_without_foreign_keys_gets_no_linked_table() -> None:
    """As on Redshift, whose repository loads no foreign keys."""
    with_keys = _manager(_shop(), relevant=SELECTED)
    without_keys = _manager(_shop(with_foreign_keys=False), relevant=SELECTED)

    linked = _tables_in(await with_keys.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=BUDGET))
    alone = _tables_in(await without_keys.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=BUDGET))

    assert len(linked) > len(SELECTED)
    assert alone == SELECTED


def _orders_with_a_key_to_customers_in(ref_schema: str | None) -> list[TableInfo]:
    """orders references the customers of ``ref_schema``; this schema (public) has customers too.

    The repositories record the referenced table by name, and its schema as ref_schema.
    """
    key_to_customers = {"column": "customer_id", "ref_table": "customers", "ref_column": "customer_id"}
    if ref_schema is not None:
        key_to_customers["ref_schema"] = ref_schema
    orders = _table("orders", [("order_id", "integer"), ("customer_id", "integer"), ("total", "numeric(10,2)")])
    return [
        _table("customers", [("customer_id", "integer"), ("legacy_code", "text")]),
        dataclasses.replace(orders, foreign_keys=[key_to_customers]),
        _table(
            "order_items",
            [("order_item_id", "integer"), ("order_id", "integer")],
            (("order_id", "orders", "order_id"),),
        ),
        *(_table(f"zz_unrelated_{number:02d}", [("id", "bigint"), ("label", "text")]) for number in range(30)),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ref_schema", "expected"),
    [
        ("crm", ["orders", "order_items"]),
        ("public", ["orders", "customers", "order_items"]),
        (None, ["orders", "customers", "order_items"]),
    ],
)
async def test_a_table_of_the_same_name_in_another_schema_is_not_linked(
    ref_schema: str | None, expected: list[str]
) -> None:
    """A key to crm.customers does not bring in the customers table of this schema."""
    manager = _manager(_orders_with_a_key_to_customers_in(ref_schema), relevant=["orders"])

    sent = _tables_in(await manager.get_optimal_schema_context("How many orders?", PG, max_tokens=200))

    assert sent == expected


@pytest.mark.asyncio
async def test_a_table_excluded_by_the_schema_filters_is_not_added() -> None:
    manager = _manager(_shop(), relevant=["orders"], schema_filters={"exclude_tables": ["employees", "order_items"]})

    sent = _tables_in(await manager.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=BUDGET))

    assert {"customers", "stores"} <= set(sent)
    assert "employees" not in sent
    assert "order_items" not in sent


@pytest.mark.asyncio
async def test_the_added_tables_carry_the_relevance_threshold() -> None:
    """build_context() drops a table under it, and sorts the added ones after the selected ones."""
    manager = _manager(_shop(), relevant=["orders"])
    cached = {table.name: table for table in await manager.get_tables()}
    selected = [{**manager._table_info_to_dict(cached["orders"]), "relevance_score": 0.9}]

    details = manager._with_linked_tables(_context(BUDGET), selected, cached)

    assert details[0] is selected[0]
    assert [table["relevance_score"] for table in details[1:]] == [RELEVANCE_THRESHOLD] * (len(details) - 1)
    assert len(details) > 1


# ── Determinism and caches ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_same_question_twice_gets_the_same_context() -> None:
    manager = _manager(_shop())

    first = await manager.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=BUDGET)
    second = await manager.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=BUDGET)

    assert first == second
    assert "Table: order_items" in first


@pytest.mark.asyncio
@pytest.mark.parametrize("max_examples", [5, 3])
async def test_a_cached_selection_gets_the_same_context_as_a_new_one(max_examples: int) -> None:
    """generate_sql() asks find_relevant_tables() for max_examples * 2 tables first."""
    cold = _manager(_shop())
    expected = await cold.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=BUDGET)

    warm = _manager(_shop())
    await warm.find_relevant_tables(REVENUE_BY_STORE, PG, max_examples * 2)
    context = await warm.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=BUDGET)

    assert context == expected
    assert "Table: order_items" in context


@pytest.mark.asyncio
async def test_the_order_of_the_repository_does_not_change_the_selection() -> None:
    """Tables with the same score are taken by name, not in the order the repository lists them.

    "unrelated records" gives the 40 unrelated tables the same score, 0.2, through the word
    "unrelated" of their names.
    """
    question = "unrelated records"
    tables = _shop()
    orders = [tables, tables[::-1], tables[17:] + tables[:17], tables[1::2] + tables[::2]]
    contexts = set()
    for listed in orders:
        manager = _manager(listed)
        contexts.add(await manager.get_optimal_schema_context(question, PG, max_tokens=BUDGET))

    assert len(contexts) == 1


@pytest.mark.asyncio
async def test_the_table_limit_is_part_of_the_key_of_the_cached_context() -> None:
    cache = _DictCache()
    contexts = []
    for limit in (DEFAULT_LIMIT, NO_FILL):
        manager = _manager(_shop(), relevant=SELECTED)
        manager.cache, manager.cache_enabled = cache, True
        manager.max_schema_tables = limit
        contexts.append(await manager.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=BUDGET))

    assert len(cache.entries) == len(contexts)
    assert len(_tables_in(contexts[0])) == DEFAULT_LIMIT
    assert _tables_in(contexts[1]) == SELECTED


# ── A schema sent whole ────────────────────────────────────────────────────

# The contexts sent for these questions, with the eight tables of the coffee chain in name
# order as PostgreSQL lists them: the tables in the order of the context, and its sha256. The
# foreign-key fill changes none of the contexts of 0.2.5; the column match that ignores
# stopwords and short words changes the order of three, as their comments say
WHOLE_SCHEMA_CONTEXTS = {
    "What was the total revenue from completed orders in November 2026?": (
        "orders customers employees order_items product_categories products reviews stores",
        "382a1287e8c835767c6c5a51ffb7839192e2be7731b109a65d83dfc342120fa7",
    ),
    # 0.2.5: stores product_categories customers reviews orders products order_items employees,
    # "a", "me", "of" and "all" found inside column names
    "Show me a list of all stores": (
        "stores customers employees order_items orders product_categories products reviews",
        "10a140ee1c782eeda6a307efd251363c6733b13f0febc1961b9bd7c37864c6d8",
    ),
    "How many stores are there in each country?": (
        "stores customers employees order_items orders product_categories products reviews",
        "10a140ee1c782eeda6a307efd251363c6733b13f0febc1961b9bd7c37864c6d8",
    ),
    # 0.2.5: orders first, "us" found inside "status" and "customer_id". No table scores 0.2
    # now, so the schema is sent by name
    "What is the average hourly rate of the baristas who still work with us?": (
        "customers employees order_items orders product_categories products reviews stores",
        "2e9cf3fc3999b95b420b0fe2b2cb22d50c2e51040c9605fa2f0b4cb3c6e2f722",
    ),
    "Top 5 products by units sold": (
        "products customers employees order_items orders product_categories reviews stores",
        "f441c9804c55cb87ed7fc61e4547328c68d635f7e1cec443de864db0b7d718af",
    ),
    "Revenue by product category last summer": (
        "products product_categories customers employees order_items orders reviews stores",
        "699c2017515db8423545589302d0c61fa13f01adea85b29df3d51270f9029652",
    ),
    "Average review rating per store": (
        "reviews stores customers employees order_items orders product_categories products",
        "8325e5cc7ea0262eb1afa17b58553ebb797b26384c6cc1ff7aac55b290edb520",
    ),
    "Which products have never been sold?": (
        "products customers employees order_items orders product_categories reviews stores",
        "f441c9804c55cb87ed7fc61e4547328c68d635f7e1cec443de864db0b7d718af",
    ),
    "How many customers signed up this year?": (
        "customers employees order_items orders product_categories products reviews stores",
        "2e9cf3fc3999b95b420b0fe2b2cb22d50c2e51040c9605fa2f0b4cb3c6e2f722",
    ),
    "Number of orders by payment method": (
        "orders customers employees order_items product_categories products reviews stores",
        "382a1287e8c835767c6c5a51ffb7839192e2be7731b109a65d83dfc342120fa7",
    ),
    "Which employees were hired in 2025?": (
        "employees customers order_items orders product_categories products reviews stores",
        "8bb8122a18649fd3aa8bc52eb75da7e6c6e262f46e8beb9e260651c40c20a2d7",
    ),
    # 0.2.5: employees customers stores products first, through the pieces the accents leave
    # ("cuál" gives "cu" and "l", "facturación" gives "n") found inside column names
    "¿Cuál fue la facturación por tienda?": (
        "customers employees order_items orders product_categories products reviews stores",
        "2e9cf3fc3999b95b420b0fe2b2cb22d50c2e51040c9605fa2f0b4cb3c6e2f722",
    ),
    "What was our best month last year?": (
        "customers employees order_items orders product_categories products reviews stores",
        "2e9cf3fc3999b95b420b0fe2b2cb22d50c2e51040c9605fa2f0b4cb3c6e2f722",
    ),
    "Gross margin by category, using unit cost": (
        "product_categories products customers employees order_items orders reviews stores",
        "ad60a25ace8b5763cfd339a7163cb18ac1e815178d4fc975f90315e72a5c0a52",
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("question", sorted(WHOLE_SCHEMA_CONTEXTS))
async def test_a_schema_that_fits_gets_the_whole_schema_context(question: str) -> None:
    manager = _manager(sorted(_coffee_chain(), key=lambda table: table.name))

    context = await manager.get_optimal_schema_context(question, PG)

    tables, digest = WHOLE_SCHEMA_CONTEXTS[question]
    assert " ".join(_tables_in(context)) == tables
    assert hashlib.sha256(context.encode()).hexdigest() == digest


@pytest.mark.asyncio
@pytest.mark.parametrize("question", sorted(WHOLE_SCHEMA_CONTEXTS))
async def test_the_order_of_the_repository_does_not_change_a_schema_sent_whole(question: str) -> None:
    """The tables after the relevant ones go by name, as PostgreSQL and MySQL 8.4 list them.

    MariaDB lists orders before order_items, and a custom repository can list them in any order.
    """
    tables = _coffee_chain()
    orders = [tables, tables[::-1], tables[3:] + tables[:3], tables[1::2] + tables[::2]]

    digests = set()
    for listed in orders:
        context = await _manager(listed).get_optimal_schema_context(question, PG)
        digests.add(hashlib.sha256(context.encode()).hexdigest())

    assert digests == {WHOLE_SCHEMA_CONTEXTS[question][1]}


# ── The setting ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_manager_takes_the_table_limit_of_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    limit = NO_FILL + 2
    monkeypatch.setattr(settings, "max_schema_tables", limit)
    manager = _manager(_shop(), relevant=SELECTED)

    sent = _tables_in(await manager.get_optimal_schema_context(REVENUE_BY_STORE, PG, max_tokens=BUDGET))

    assert manager.max_schema_tables == limit
    assert len(sent) == limit


def test_the_table_limit_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NLP2SQL_MAX_SCHEMA_TABLES", raising=False)
    assert Settings().max_schema_tables == DEFAULT_LIMIT

    for limit in (NO_FILL, 35):
        monkeypatch.setenv("NLP2SQL_MAX_SCHEMA_TABLES", str(limit))
        assert Settings().max_schema_tables == limit


@pytest.mark.parametrize("value", ["", " "])
def test_an_empty_table_limit_counts_as_unset(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """An MCP client that expands an unset ``${NLP2SQL_MAX_SCHEMA_TABLES}`` to nothing starts the server."""
    monkeypatch.setenv("NLP2SQL_MAX_SCHEMA_TABLES", value)

    assert Settings().max_schema_tables == DEFAULT_LIMIT


@pytest.mark.parametrize("value", ["ten", "10.5"])
def test_a_table_limit_that_is_not_a_whole_number_is_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("NLP2SQL_MAX_SCHEMA_TABLES", value)

    with pytest.raises(ValidationError, match="NLP2SQL_MAX_SCHEMA_TABLES"):
        Settings()


@pytest.mark.parametrize("value", ["9", "0", "-1"])
def test_a_table_limit_under_ten_is_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Fewer would leave out relevant tables that the intent plan of the prompt still names."""
    monkeypatch.setenv("NLP2SQL_MAX_SCHEMA_TABLES", value)

    with pytest.raises(ValidationError, match="NLP2SQL_MAX_SCHEMA_TABLES"):
        Settings()
