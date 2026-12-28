"""Every column of a PostgreSQL result has its own key in the rows (#187).

PostgreSQL names an aggregate without an alias after its function, and a join can return
the ``id`` of two tables: the rows held one value for all the columns of one name. Here
the rows are compared with what psycopg2 returns for the same SQL as tuples. The Redshift
repository reads rows with the same function, so it runs here too, against PostgreSQL.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import psycopg2
import pytest
from fakes.fake_openai import FakeOpenAI
from fakes.mcp_tools import call_tools

import nlp2sql
from nlp2sql import ProviderConfig
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.adapters.redshift_adapter import RedshiftRepository

pytestmark = pytest.mark.integration

TWO_COUNTS = "SELECT COUNT(*), COUNT(DISTINCT user_id) FROM orders"
JOIN = "FROM orders o JOIN users u ON u.id = o.user_id ORDER BY o.id"

QUERIES = {
    "aggregates": (
        "SELECT COUNT(*), COUNT(DISTINCT user_id), SUM(id), SUM(user_id) FROM orders",
        ["count", "count_2", "sum", "sum_2"],
    ),
    "join": (f"SELECT u.id, o.id {JOIN}", ["id", "id_2"]),
    "aliases": (
        "SELECT SUM(id) AS total, SUM(user_id) AS total, COUNT(*) AS total FROM orders",
        ["total", "total_2", "total_3"],
    ),
    "no-name": ("SELECT 1, 'x', 2.5", ["?column?", "?column?_2", "?column?_3"]),
    "a-later-n_2": ("SELECT 1 AS n, 2 AS n, 3 AS n_2, 4 AS n", ["n", "n_3", "n_2", "n_4"]),
    "case": ('SELECT 1 AS "id", 2 AS "ID", 3 AS "id"', ["id", "ID", "id_2"]),
    "no-rows": ("SELECT id, id FROM orders WHERE id < 0", ["id", "id_2"]),
    # A result without a repeated name is as before
    "nothing-repeats": ("SELECT id, user_id, total_amount FROM orders ORDER BY id", ["id", "user_id", "total_amount"]),
    "no-columns": ("SELECT FROM orders", []),
}
# LIMIT cap + 1 on a client cursor, the server-side cursor (LIMIT ALL keeps nlp2sql's LIMIT
# out), and every row
READS = [("", 1000), (" LIMIT ALL", 1000), ("", None)]


def _tuples(url: str, sql: str) -> list[tuple]:
    with psycopg2.connect(url) as conn, conn.cursor() as cursor:
        cursor.execute(sql)
        return cursor.fetchall()


def _repositories(url: str) -> list[PostgreSQLRepository | RedshiftRepository]:
    return [PostgreSQLRepository(url), RedshiftRepository(url.replace("postgresql://", "redshift://"))]


@pytest.mark.asyncio
@pytest.mark.parametrize(("sql", "columns"), QUERIES.values(), ids=QUERIES.keys())
async def test_the_columns_are_the_keys_of_the_whole_row(postgres_available: str, sql: str, columns: list[str]) -> None:
    expected = _tuples(postgres_available, sql)

    for repository in _repositories(postgres_available):
        for own_limit, limit in READS:
            result = await repository.execute_query(sql + own_limit, limit=limit)

            read = (type(repository).__name__, own_limit, limit)
            assert result["columns"] == columns, read
            assert [list(row) for row in result["results"]] == [columns] * len(expected), read
            assert [tuple(row[name] for name in columns) for row in result["results"]] == expected, read


@pytest.mark.asyncio
async def test_select_star_over_a_join_keeps_every_column(postgres_available: str) -> None:
    sql = f"SELECT * {JOIN}"

    result = await PostgreSQLRepository(postgres_available).execute_query(sql)

    # 12 columns of orders and 13 of users: only id is in both
    assert len(result["columns"]) == len(set(result["columns"])) == 25  # noqa: PLR2004
    assert [name for name in result["columns"] if name.startswith("id")] == ["id", "id_2"]
    assert [tuple(row.values()) for row in result["results"]] == _tuples(postgres_available, sql)


@pytest.mark.asyncio
@pytest.mark.parametrize(("own_limit", "limit"), READS, ids=["cap", "server-side", "no-cap"])
async def test_the_values_keep_their_types(postgres_available: str, own_limit: str, limit: int | None) -> None:
    sql = "SELECT 1.50 AS v, DATE '2026-01-02' AS v, NULL AS v, TRUE AS v, '{\"a\": 1}'::jsonb AS v, ARRAY[1, 2] AS v"

    result = await PostgreSQLRepository(postgres_available).execute_query(sql + own_limit, limit=limit)

    values = list(result["results"][0].values())
    assert values == [Decimal("1.50"), datetime.date(2026, 1, 2), None, True, {"a": 1}, [1, 2]]
    assert [type(value) for value in values] == [Decimal, datetime.date, type(None), bool, dict, list]


@pytest.mark.asyncio
async def test_the_widest_result_keeps_every_value(postgres_available: str) -> None:
    # 1664 columns are the most PostgreSQL returns
    sql = f"SELECT {', '.join(f'{number} AS n' for number in range(1, 1665))}"

    result = await PostgreSQLRepository(postgres_available).execute_query(sql)

    assert result["columns"] == ["n", *(f"n_{number}" for number in range(2, 1665))]
    assert list(result["results"][0].values()) == list(range(1, 1665))


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_caches")
async def test_ask_returns_both_values(postgres_available: str, fake_openai: FakeOpenAI) -> None:
    fake_openai.sql = TWO_COUNTS
    nlp = await nlp2sql.connect(postgres_available, provider=ProviderConfig(provider="openai", api_key="sk-test"))

    for max_rows in (1000, None):
        result = await nlp.ask("How many orders, and from how many users?", validate=True, max_rows=max_rows)

        assert result.is_valid, result.validation
        assert result.columns == ["count", "count_2"]
        assert result.rows == [{"count": 12, "count_2": 7}]


def test_mcp_tools_return_both_values(postgres_available: str, fake_openai: FakeOpenAI, tmp_path: Path) -> None:
    fake_openai.sql = TWO_COUNTS

    results = call_tools(
        {
            "run_sql": ("run_sql", {"sql": TWO_COUNTS}),
            "ask_database": ("ask_database", {"question": "How many orders and users?", "execute": True}),
        },
        cwd=tmp_path,
        env={
            "NLP2SQL_DEFAULT_DB_URL": postgres_available,
            "NLP2SQL_LLM_BASE_URL": fake_openai.base_url,
            "NLP2SQL_EMBEDDINGS_DIR": str(tmp_path / "embeddings"),
            "NLP2SQL_EXAMPLES_DIR": str(tmp_path / "examples"),
        },
        # No embedding model, installed or not: the schema fits in the prompt without one
        setup='import sys; sys.modules["sentence_transformers"] = None',
    )

    assert results["run_sql"]["columns"] == ["count", "count_2"]
    for tool in ("run_sql", "ask_database"):
        assert results[tool]["results"] == [{"count": 12, "count_2": 7}], tool
