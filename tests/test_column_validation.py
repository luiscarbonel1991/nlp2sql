"""Tests for column validation in QueryGenerationService."""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import nlp2sql
from nlp2sql import ProviderConfig
from nlp2sql.adapters import mysql_repository
from nlp2sql.adapters.regex_query_validator import RegexQueryValidator
from nlp2sql.core.entities import DatabaseType
from nlp2sql.services.query_service import QueryGenerationService


def _make_table(name: str, columns: list[str]):
    """Create a mock TableInfo-like object."""
    table = MagicMock()
    table.name = name
    table.columns = [{"name": c} for c in columns]
    return table


def _make_service(tables: list) -> QueryGenerationService:
    """Create a service with mocked schema manager and regex query validator."""
    service = object.__new__(QueryGenerationService)
    service.schema_manager = MagicMock()
    service.schema_manager.get_tables = AsyncMock(return_value=tables)
    service.query_validator = RegexQueryValidator()
    return service


TABLES = [
    _make_table(
        "orders",
        [
            "order_id",
            "order_date",
            "customer_id",
            "total_amount",
            "shipping_cost",
            "status",
            "store_name",
        ],
    ),
    _make_table(
        "customers",
        [
            "customer_id",
            "name",
            "email",
            "country",
            "created_at",
        ],
    ),
    _make_table(
        "products",
        [
            "product_id",
            "title",
            "price",
            "category",
            "revenue",
        ],
    ),
]


class TestValidateColumnNames:
    """Tests for _validate_column_names method."""

    @pytest.fixture
    def service(self):
        return _make_service(TABLES)

    @pytest.mark.asyncio
    async def test_valid_columns_no_errors(self, service):
        sql = "SELECT SUM(total_amount) FROM orders WHERE order_date >= '2025-01-01'"
        errors = await service._validate_column_names(sql)
        assert errors == []

    @pytest.mark.asyncio
    async def test_invalid_column_with_close_match(self, service):
        sql = "SELECT SUM(amount) FROM orders"
        errors = await service._validate_column_names(sql)
        assert len(errors) == 1
        assert "amount" in errors[0]
        assert "total_amount" in errors[0]

    @pytest.mark.asyncio
    async def test_column_from_wrong_table_with_close_match(self, service):
        """'cost' is a substring of 'shipping_cost' in orders, so it gets flagged."""
        sql = "SELECT SUM(cost) FROM orders"
        errors = await service._validate_column_names(sql)
        assert len(errors) >= 1
        assert "cost" in errors[0]
        assert "shipping_cost" in errors[0]

    @pytest.mark.asyncio
    async def test_alias_excluded(self, service):
        sql = "SELECT SUM(total_amount) AS total_revenue FROM orders"
        errors = await service._validate_column_names(sql)
        assert errors == []

    @pytest.mark.asyncio
    async def test_cte_names_excluded(self, service):
        sql = """
        WITH monthly_orders AS (
            SELECT order_date, SUM(total_amount) AS total FROM orders GROUP BY order_date
        )
        SELECT * FROM monthly_orders
        """
        errors = await service._validate_column_names(sql)
        assert not any("monthly_orders" in e for e in errors)

    @pytest.mark.asyncio
    async def test_table_alias_excluded(self, service):
        sql = "SELECT o.total_amount FROM orders o WHERE o.order_date >= '2025-01-01'"
        errors = await service._validate_column_names(sql)
        assert errors == []

    @pytest.mark.asyncio
    async def test_short_tokens_excluded(self, service):
        sql = """
        WITH o AS (SELECT order_id, total_amount FROM orders)
        SELECT o.order_id FROM o
        """
        errors = await service._validate_column_names(sql)
        assert not any("'o'" in e for e in errors)

    @pytest.mark.asyncio
    async def test_string_literals_excluded(self, service):
        sql = "SELECT * FROM orders WHERE status = 'completed'"
        errors = await service._validate_column_names(sql)
        assert not any("completed" in e.lower() for e in errors)

    @pytest.mark.asyncio
    async def test_sql_keywords_excluded(self, service):
        sql = "SELECT SUM(total_amount) FROM orders GROUP BY order_date ORDER BY order_date DESC"
        errors = await service._validate_column_names(sql)
        assert errors == []

    @pytest.mark.asyncio
    async def test_per_table_validation(self, service):
        """store_name is only in orders, not in customers."""
        sql = "SELECT store_name FROM customers"
        errors = await service._validate_column_names(sql)
        assert len(errors) >= 1
        assert "customers" in errors[0]

    @pytest.mark.asyncio
    async def test_no_tables_referenced_returns_empty(self, service):
        sql = "SELECT 1"
        errors = await service._validate_column_names(sql)
        assert errors == []

    @pytest.mark.asyncio
    async def test_schema_unavailable_returns_empty(self):
        service = object.__new__(QueryGenerationService)
        service.schema_manager = MagicMock()
        service.schema_manager.get_tables = AsyncMock(side_effect=Exception("no cache"))
        service.query_validator = RegexQueryValidator()
        errors = await service._validate_column_names("SELECT * FROM foo")
        assert errors == []

    @pytest.mark.asyncio
    async def test_multiple_ctes_excluded(self, service):
        sql = """
        WITH jan AS (SELECT store_name, SUM(total_amount) AS total FROM orders GROUP BY store_name),
        feb AS (SELECT store_name, SUM(total_amount) AS total FROM orders GROUP BY store_name)
        SELECT jan.store_name, feb.total - jan.total AS growth
        FROM jan JOIN feb ON jan.store_name = feb.store_name
        """
        errors = await service._validate_column_names(sql)
        assert not any("jan" in e or "feb" in e for e in errors)
        assert not any("growth" in e for e in errors)

    @pytest.mark.asyncio
    async def test_join_validates_both_tables(self, service):
        sql = "SELECT o.total_amount, c.name FROM orders o JOIN customers c ON o.customer_id = c.customer_id"
        errors = await service._validate_column_names(sql)
        assert errors == []

    @pytest.mark.asyncio
    async def test_schema_prefix_stripped(self, service):
        sql = "SELECT total_amount FROM public.orders WHERE order_date >= '2025-01-01'"
        errors = await service._validate_column_names(sql)
        assert errors == []


SHOP = [
    *TABLES,
    _make_table("order items", ["order_id", "Unit Price", "date"]),
    _make_table("people", ["person_id", "first_name", "last_name", "current_city", "hired_time", "code", "year"]),
    _make_table("city", ["city_id", "Day Rate", "unknown_total", "set_size"]),
]

CORRECT_SQL = {
    "alias-without-as": "SELECT status, COUNT(*) total FROM orders GROUP BY status ORDER BY total DESC",
    "alias-of-two-words": 'SELECT SUM(total_amount) AS "Total Spent" FROM orders ORDER BY "Total Spent" DESC',
    "alias-of-two-words-without-as": 'SELECT SUM(total_amount) "Total Spent" FROM orders',
    "alias-in-backticks": "SELECT SUM(`total_amount`) `Total Spent` FROM `orders` ORDER BY `Total Spent`",
    "alias-in-single-quotes": "SELECT SUM(total_amount) AS 'Order Status' FROM `orders` ORDER BY `Order Status`",
    "alias-of-a-case": "SELECT CASE WHEN total_amount > 9 THEN 'big' ELSE 'small' END amount FROM orders",
    "alias-of-a-cast": "SELECT total_amount::numeric(10, 2) amount, status::text AS status_text FROM orders",
    "alias-of-an-array-item": "SELECT (ARRAY_AGG(status))[1] first_status FROM orders",
    "alias-of-a-test": "SELECT status IS UNKNOWN no_status FROM orders",
    "alias-used-by-the-query-around": "SELECT t.amount FROM (SELECT SUM(total_amount) amount FROM orders) t",
    "function-named-like-a-column": "SELECT status_label(status), date_part('year', order_date) FROM orders",
    "column-named-after-its-function": "SELECT t.count FROM (SELECT COUNT(*) FROM customers) t",
    "column-named-after-another-function": (
        "SELECT t.status_label FROM (SELECT status_label(status) FROM orders) t JOIN orders o ON true"
    ),
    "field-of-extract": "SELECT EXTRACT(isoyear FROM hired_on) FROM people",
    "schema-before-the-table": "SELECT order_id FROM order_status.orders",
    "schema-before-the-column": "SELECT order_status.orders.status FROM order_status.orders",
    "column-with-a-space": 'SELECT "Day Rate" FROM city',
    "table-with-a-space": 'SELECT i."Unit Price" FROM public."order items" i',
    "table-as-a-value": "SELECT COUNT(city) FROM city",
    "name-of-two-letters": "SELECT o.id FROM orders o",
    "comma-join": "SELECT c.name, p.last_name FROM people p, customers c WHERE c.customer_id = p.person_id",
    "comments": "-- the amount by status\nSELECT status /* status_code */ FROM orders",
    "string-in-dollars": "SELECT $$the amount$$ FROM orders",
    "mysql-string-in-double-quotes": 'SELECT CONCAT("the first_name: ", `first_name`) FROM `people`',
    "mysql-character-set": "SELECT CONVERT(first_name USING unicode), _latin1'x' FROM people",
    "collation": "SELECT first_name FROM people ORDER BY last_name COLLATE utf8mb4_unicode_ci",
    "nulls-last": "SELECT first_name FROM people ORDER BY last_name DESC NULLS LAST",
    "fetch-first": "SELECT code FROM people ORDER BY code FETCH FIRST 5 ROWS ONLY",
    "window-frame": (
        "SELECT SUM(person_id) OVER (ORDER BY last_name ROWS BETWEEN 6 PRECEDING AND CURRENT ROW) FROM people"
    ),
    "grouping-sets": "SELECT city_id FROM city GROUP BY GROUPING SETS ((city_id), ())",
    "time-zone": "SELECT CAST(hired_time AS timestamp with time zone), TIME '10:00' FROM people",
    "named-window": "SELECT AVG(price) OVER price_window FROM products WINDOW price_window AS (ORDER BY price)",
    "recursive-cte-with-columns": (
        "WITH RECURSIVE days (order_date_from) AS (SELECT 1 UNION ALL SELECT order_date_from + 1 FROM days) "
        "SELECT order_date_from, status FROM days JOIN orders ON order_id = order_date_from"
    ),
    "cte-with-the-name-of-a-table": (
        "WITH orders AS (SELECT SUM(total_amount) AS amount FROM shop.orders) SELECT o.amount FROM orders o"
    ),
    "alias-of-a-table-and-of-a-subquery": (
        "SELECT x.total_amount FROM orders x UNION SELECT x.amount FROM (SELECT total_amount AS amount FROM orders) x"
    ),
    "columns-of-values": (
        "SELECT v.country_name FROM (VALUES ('UY')) v(country_name) JOIN customers c ON c.country = v.country_name"
    ),
    "columns-of-a-function": (
        "SELECT r.status_code FROM orders CROSS JOIN json_to_record('{}') AS r(status_code int, amount numeric) "
        "UNION SELECT total FROM json_to_record('{}') AS (total int) JOIN orders ON true"
    ),
    "table-outside-the-schema": "SELECT o.status, x.status_code FROM orders o JOIN crm.audit x ON x.id = o.order_id",
    "column-of-a-table-outside-the-schema": "SELECT SUM(amount) AS amount FROM orders JOIN crm.audit ON true",
    "column-of-a-function-in-from": "SELECT r.amount FROM orders JOIN sales_report(2025) r ON true",
    "parameter": (
        "SELECT order_id FROM orders WHERE status = :order_status AND total_amount > @amount "
        "AND total_amount<:amount AND total_amount < @amount AND total_amount=@amount"
    ),
    "is-distinct-from": "SELECT order_id FROM orders WHERE status IS DISTINCT FROM store_name",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", CORRECT_SQL.values(), ids=CORRECT_SQL.keys())
async def test_correct_sql_has_no_missing_column(sql: str) -> None:
    assert await RegexQueryValidator().validate_columns(sql, SHOP) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM orders ORDER BY id DESC NULLS FIRST, status DESC NULLS LAST OFFSET 5 ROWS FETCH NEXT ROW ONLY",
        "SELECT id FROM orders ORDER BY id FETCH FIRST ROW ONLY",
        "SELECT id FROM orders ORDER BY id FETCH FIRST 5 ROWS WITH TIES",
        "SELECT SUM(id) OVER (ORDER BY id ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING) FROM orders",
        "SELECT SUM(id) OVER (ORDER BY id RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) FROM orders",
        "SELECT SUM(id) OVER (ORDER BY id GROUPS UNBOUNDED PRECEDING) FROM orders",
        "SELECT SUM(id) OVER (ROWS CURRENT ROW) FROM orders",
        "SELECT status, COUNT(*) FROM orders GROUP BY GROUPING SETS ((status), ())",
        "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY id) FILTER (WHERE id > 5) FROM orders",
        "SELECT timestamp with time zone '2025-01-01', TIME '10:00', NOW() AT TIME ZONE 'UTC' FROM orders",
        "SELECT TRIM(BOTH ' ' FROM status), SUBSTRING(status FROM 1 FOR 3), id::double precision FROM orders",
        "SELECT id FROM orders WHERE (id > 1) IS UNKNOWN OR status SIMILAR TO 'a%' ESCAPE '!' FOR SHARE",
        "SELECT id FROM orders WHERE id BETWEEN SYMMETRIC 5 AND 1 AND id = ANY (ARRAY[1, 2])",
        "SELECT x.n FROM ONLY orders, unnest(ARRAY[1, 2]) WITH ORDINALITY AS x(v, n)",
        "SELECT DISTINCT ON (status) status, id newest FROM orders ORDER BY status, id DESC",
        "SELECT id DIV 2 half, id MOD 2 odd, id XOR 1 mixed, status RLIKE 'b' other FROM orders FORCE INDEX (PRIMARY)",
        "SELECT CONVERT(status USING utf8mb4) COLLATE utf8mb4_unicode_ci plain, _utf8mb4'x' intro FROM orders",
        "SELECT GROUP_CONCAT(DISTINCT status ORDER BY status DESC SEPARATOR ', ') listed FROM orders",
        "SELECT TRY_CAST(status AS smallint) code, LAG(id) IGNORE NULLS OVER (ORDER BY id) before FROM orders",
    ],
)
async def test_a_word_of_the_language_is_not_a_column(sql: str) -> None:
    # A column's name is close to every word, so any word taken for a column is reported
    words = set(re.findall(r"[a-z_]\w+", sql.lower())) - {"id", "status"}
    orders = _make_table("orders", ["id", "status", *(f"{word}_x" for word in words)])

    assert await RegexQueryValidator().validate_columns(sql, [orders]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sql", "missing"),
    [
        ("SELECT statuss FROM orders", "statuss"),
        ('SELECT "statuss" FROM orders', "statuss"),
        ("SELECT o.statu FROM public.orders o", "statu"),
        ('SELECT "Total Amounts" FROM orders', "total amounts"),
        ('SELECT "Unit Pric" FROM "order items"', "unit pric"),
        ("SELECT COUNT(*) total FROM orders WHERE total_amounts > 5", "total_amounts"),
        # The alias comes after the name, or the name has the table before it
        ("SELECT SUM(amount) amount FROM orders", "amount"),
        ("SELECT SUM(amount) AS amount FROM orders", "amount"),
        ("SELECT SUM(total_amount) amount FROM orders o WHERE o.amount > 5", "amount"),
        ("SELECT SUM(total_amount) amount FROM orders AS o WHERE o.amount > 5", "amount"),
        ("SELECT SUM(total_amount) amount, status o FROM orders o WHERE o.amount > 5", "amount"),
        ("SELECT SUM(total_amount) amount FROM orders o JOIN customers c ON true WHERE o.amount > 5", "amount"),
        # PostgreSQL names a column after its function, in the SELECT list only
        ("SELECT order_id FROM orders WHERE AMOUNT(status) = 5 ORDER BY amount", "amount"),
        ("SELECT AMOUNT(status) FROM orders WHERE amount > 5", "amount"),
        ("SELECT AMOUNT(status) AS label FROM orders ORDER BY amount", "amount"),
        ("SELECT AMOUNT(5) WITHIN GROUP (ORDER BY amount) FROM orders", "amount"),
        ("SELECT DISTINCT ON (status) amount FROM orders", "amount"),
        ("SELECT TOP 5 amount FROM orders", "amount"),
        ("SELECT EXTRACT(year FROM order_dates) FROM orders", "order_dates"),
        ("SELECT order_id FROM orders WHERE status IS DISTINCT FROM amount", "amount"),
        ("SELECT statuss FROM (orders o CROSS JOIN customers c)", "statuss"),
        ("SELECT c.name FROM customers c, orders o WHERE o.customer = c.customer_id", "customer"),
        ("SELECT name FROM customers WHERE EXISTS (SELECT 1 FROM orders WHERE statuss = 'x')", "statuss"),
        ("WITH t AS (SELECT cost FROM orders) SELECT * FROM t", "cost"),
        ("WITH t AS (SELECT SUM(amount) FROM orders), u (amount) AS (SELECT * FROM t) SELECT amount FROM u", "amount"),
        ("WITH t AS MATERIALIZED (SELECT amount FROM orders) SELECT * FROM t", "amount"),
        ("SELECT order_id FROM orders ORDER BY status, amount DESC NULLS LAST", "amount"),
        ("DELETE FROM orders WHERE amount > 5", "amount"),
        # Only MySQL takes a string as an alias
        ("SELECT E'amount', amount FROM orders", "amount"),
    ],
)
async def test_a_misspelt_column_is_found(sql: str, missing: str) -> None:
    errors = await RegexQueryValidator().validate_columns(sql, SHOP)

    assert len(errors) == 1
    assert errors[0].startswith(f"Column '{missing}' not found in tables (")


# On MySQL and MariaDB: "..." is a string and # starts a comment, also in a query without backticks
CORRECT_MYSQL = {
    "value": 'SELECT order_id FROM orders WHERE status = "status unknown"',
    "values": 'SELECT order_id FROM orders WHERE store_name IN ("Main", "store_name 2", "status")',
    "pattern": 'SELECT order_id FROM orders WHERE store_name LIKE "%status%"',
    "text-in-a-function": 'SELECT CONCAT("status: ", status), DATE_FORMAT(order_date, "%Y status") FROM orders',
    "separator": 'SELECT GROUP_CONCAT(status SEPARATOR " status ") FROM orders',
    "path-in-json": 'SELECT status->"$.status_code", status->>"$.status" FROM orders',
    "after-the-from-of-a-function": 'SELECT TRIM(LEADING "the status" FROM "the status_code") FROM orders',
    "comment": "SELECT order_id # status_code, not status\nFROM orders # amounts",
    "comment-mark-in-a-value": 'SELECT order_id FROM orders WHERE store_name = "# 5" OR status = "status -- 5"',
    "backslash": r"""SELECT 'C:\\status_code\\', "50\% status", '\n status_code' FROM orders""",
    "backslash-before-a-quote": r"""SELECT 'it\'s the status_code', "a \"status_code\"" FROM orders""",
    "character-set": """SELECT _utf8mb4'status_code', _utf8mb4"status_code", N'status_code' FROM orders""",
    "character-set-named-like-a-column": """SELECT _utf8mb4'x' COLLATE utf8mb4_bin, _utf8mb4"x" FROM charsets""",
    "typed-value": 'SELECT order_id FROM orders WHERE order_date > TIMESTAMP "2025-01-01" OR hired_time > TIME "10:00"',
    "partition": "SELECT status FROM orders PARTITION (status_new, amount) customer WHERE customer.order_id = 5",
    "alias": 'SELECT SUM(total_amount) AS "Total Amounts" FROM orders ORDER BY `Total Amounts`',
    "alias-without-as": 'SELECT SUM(total_amount) "Total Amounts" FROM orders ORDER BY `Total Amounts`',
    "alias-in-single-quotes": "SELECT SUM(total_amount) 'Total Amounts' FROM orders ORDER BY `Total Amounts`",
    # With sql_mode ANSI_QUOTES, "..." is a name
    "name-of-a-table": 'SELECT status, email FROM "orders" JOIN "customers" ON "orders"."status" = "customers"."name"',
    "name-after-the-schema": 'SELECT status, email FROM shop."orders" "o", "shop"."customers" WHERE "o".status = name',
    "name-of-a-cte": 'WITH "t" ("status_name") AS (SELECT status FROM orders) SELECT status_name FROM "t", orders',
}


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", CORRECT_MYSQL.values(), ids=CORRECT_MYSQL.keys())
async def test_correct_mysql_has_no_missing_column(sql: str) -> None:
    tables = [*SHOP, _make_table("charsets", ["utf8mb4"])]

    assert await RegexQueryValidator(DatabaseType.MYSQL).validate_columns(sql, tables) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sql", "missing"),
    [
        ('SELECT statuss FROM orders WHERE store_name = "status unknown"', "statuss"),
        ("SELECT status # the amount\n, amount FROM orders", "amount"),
        ("SELECT `statuss` FROM orders", "statuss"),
        ("SELECT statuss FROM orders WHERE store_name = 'C:\\\\'", "statuss"),
        ("SELECT statuss FROM orders WHERE store_name = _utf8mb4'x'", "statuss"),
        ('SELECT COUNT(*) "Orders" FROM orders WHERE amount > 5', "amount"),
        ("SELECT 5--1 FROM orders WHERE amount > 5", "amount"),
        ("SELECT SQL_NO_CACHE amount FROM orders", "amount"),
        ("SELECT 'amount', N'amount', amount FROM orders", "amount"),
        ("SELECT order_id FROM orders WHERE status = 'an' 'amount' AND amount > 5", "amount"),
        ("SELECT AMOUNT(status) FROM orders ORDER BY amount", "amount"),
        # In MySQL a time has digits, so this is a column and its alias with sql_mode ANSI_QUOTES
        ('SELECT time "Hired" FROM people', "time"),
        ("SELECT STRAIGHT_JOIN amount FROM orders", "amount"),
        ("SELECT first_names FROM orders STRAIGHT_JOIN people", "first_names"),
        ("SELECT order_id FROM orders WHERE store_name = 'amount' AND amount > 5", "amount"),
        # With sql_mode ANSI_QUOTES: the table and what stands next to a dot can only be names
        ('SELECT amount FROM "orders"', "amount"),
        ('SELECT "o"."amount" FROM "orders" "o"', "amount"),
        ('SELECT SUM(total_amount) amount FROM orders "o" WHERE "o".amount > 5', "amount"),
    ],
)
async def test_a_misspelt_column_is_found_in_mysql(sql: str, missing: str) -> None:
    errors = await RegexQueryValidator(DatabaseType.MYSQL).validate_columns(sql, SHOP)

    assert len(errors) == 1
    assert errors[0].startswith(f"Column '{missing}' not found in tables (")


@pytest.mark.asyncio
@pytest.mark.parametrize("database_type", [None, DatabaseType.POSTGRES, DatabaseType.REDSHIFT])
async def test_double_quotes_are_names_on_other_databases(database_type: DatabaseType | None) -> None:
    validator = RegexQueryValidator(database_type)

    assert len(await validator.validate_columns('SELECT "statuss" FROM orders', SHOP)) == 1
    # A backtick in a value does not make it a query of MySQL
    assert len(await validator.validate_columns("SELECT \"statuss\" FROM orders WHERE status <> '`'", SHOP)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "missing"),
    [
        ("mysql://user:pass@localhost:3306/shop", 0),
        ("mariadb://user:pass@localhost:3306/shop", 0),
        ("postgresql://user:pass@localhost:5432/shop", 1),
    ],
)
async def test_a_service_checks_the_columns_by_the_rules_of_its_database(
    url: str, missing: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PyMySQL is an optional dependency, and nothing here connects
    monkeypatch.setattr(mysql_repository, "_load_driver", SimpleNamespace)
    service = nlp2sql.create_query_service(url, provider_config=ProviderConfig(provider="openai", api_key="sk-test"))
    sql = 'SELECT order_id FROM orders WHERE status = "status unknown"'

    assert len(await service.query_validator.validate_columns(sql, SHOP)) == missing


@pytest.mark.parametrize("column", ["2do_apellido", "1er_nombre", "2e_adresse", "3rd_party_id", "2024_total", "30days"])
@pytest.mark.parametrize(
    "form",
    [
        "SELECT {} FROM clientes",
        "SELECT id FROM clientes WHERE {} = 'Ruiz' ORDER BY {} DESC",
        "SELECT COUNT({}) FROM clientes GROUP BY {}",
        "SELECT c.{} FROM clientes c WHERE c.{} IS NOT NULL",
        "SELECT clientes.{} FROM shop.clientes",
        "SELECT `{}` FROM clientes",
    ],
)
@pytest.mark.asyncio
async def test_a_mysql_name_that_starts_with_a_digit_is_not_a_missing_column(form: str, column: str) -> None:
    tables = [_make_table("clientes", ["id", column])]

    assert await RegexQueryValidator(DatabaseType.MYSQL).validate_columns(form.replace("{}", column), tables) == []


@pytest.mark.asyncio
async def test_text_the_read_only_check_cannot_read_has_no_missing_column() -> None:
    assert await RegexQueryValidator().validate_columns("SELECT amount FROM orders WHERE status = 'it", SHOP) == []


@pytest.mark.asyncio
async def test_only_the_columns_of_the_referenced_tables_are_read() -> None:
    # A schema can have thousands of tables
    class Table:
        def __init__(self, name: str) -> None:
            self.name = name

        @property
        def columns(self) -> list[dict[str, str]]:
            read.append(self.name)
            return [{"name": "Unit Price"}]

    read: list[str] = []
    tables = [Table(f"events-{number}") for number in range(100)]

    assert await RegexQueryValidator().validate_columns('SELECT "Unit Price" FROM "events-7"', tables) == []
    assert read == ["events-7"]
