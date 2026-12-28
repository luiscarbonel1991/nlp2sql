"""Every column of a MySQL or MariaDB result has its own key in the rows (#187).

PyMySQL's DictCursor gives the second column of a name another key, ``o.id`` or ``.total``,
while ``columns`` said ``id`` twice, and a third column of that name took the key of the
second. Here the rows are compared with what PyMySQL returns for the same SQL as tuples.
"""

import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fakes.fake_openai import FakeOpenAI
from fakes.mcp_tools import call_tools

pymysql = pytest.importorskip("pymysql")

import nlp2sql  # noqa: E402 - after the driver check
from nlp2sql import ProviderConfig  # noqa: E402
from nlp2sql.adapters.mysql_repository import MySQLRepository  # noqa: E402

pytestmark = pytest.mark.integration

THREE_TOTALS = "SELECT SUM(id) AS total, SUM(user_id) AS total, COUNT(*) AS total FROM orders"
JOIN = "FROM orders o JOIN users u ON u.id = o.user_id ORDER BY o.id"

QUERIES = {
    # MySQL names an aggregate after its text, so these do not repeat
    "aggregates": (
        "SELECT COUNT(*), COUNT(DISTINCT user_id), SUM(id), SUM(user_id) FROM orders",
        ["COUNT(*)", "COUNT(DISTINCT user_id)", "SUM(id)", "SUM(user_id)"],
    ),
    "same-aggregate": ("SELECT COUNT(*), COUNT(*) FROM orders", ["COUNT(*)", "COUNT(*)_2"]),
    "join": (f"SELECT u.id, o.id {JOIN}", ["id", "id_2"]),
    "aliases": (THREE_TOTALS, ["total", "total_2", "total_3"]),
    "a-later-n_2": ("SELECT 1 AS n, 2 AS n, 3 AS n_2, 4 AS n", ["n", "n_3", "n_2", "n_4"]),
    "case": ("SELECT 1 AS id, 2 AS ID, 3 AS id", ["id", "ID", "id_2"]),
    "empty-name": ("SELECT '', ''", ["", "_2"]),
    "no-rows": ("SELECT id, id FROM orders WHERE id < 0", ["id", "id_2"]),
    # A result without a repeated name is as before
    "nothing-repeats": ("SELECT id, user_id, total_amount FROM orders ORDER BY id", ["id", "user_id", "total_amount"]),
}
# With nlp2sql's LIMIT, with one of the SQL's own above the cap, and every row
READS = [("", 1000), (" LIMIT 5000", 1000), ("", None)]


def _tuples(url: str, sql: str) -> list[tuple]:
    parts = urlsplit(url)
    connection = pymysql.connect(
        host=parts.hostname,
        port=parts.port,
        user=parts.username,
        password=parts.password,
        database=parts.path.lstrip("/"),
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql)
            return list(cursor.fetchall())
    finally:
        connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("sql", "columns"), QUERIES.values(), ids=QUERIES.keys())
async def test_the_columns_are_the_keys_of_the_whole_row(mysql_available: str, sql: str, columns: list[str]) -> None:
    expected = _tuples(mysql_available, sql)
    repository = MySQLRepository(mysql_available)

    for own_limit, limit in READS:
        result = await repository.execute_query(sql + own_limit, limit=limit)

        read = (own_limit, limit)
        assert result["columns"] == columns, read
        assert [list(row) for row in result["results"]] == [columns] * len(expected), read
        assert [tuple(row[name] for name in columns) for row in result["results"]] == expected, read


@pytest.mark.asyncio
async def test_select_star_over_a_join_keeps_every_column(mysql_available: str) -> None:
    sql = f"SELECT * {JOIN}"

    result = await MySQLRepository(mysql_available).execute_query(sql)

    # 12 columns of orders and 13 of users: only id is in both
    assert len(result["columns"]) == len(set(result["columns"])) == 25  # noqa: PLR2004
    assert [name for name in result["columns"] if name.startswith("id")] == ["id", "id_2"]
    assert [tuple(row.values()) for row in result["results"]] == _tuples(mysql_available, sql)


@pytest.mark.asyncio
@pytest.mark.parametrize(("own_limit", "limit"), READS, ids=["cap", "own-limit", "no-cap"])
async def test_the_values_keep_their_types(mysql_available: str, own_limit: str, limit: int | None) -> None:
    sql = "SELECT 1.50 AS v, DATE('2026-01-02') AS v, NULL AS v, 'a' AS v, x'ff' AS v"

    result = await MySQLRepository(mysql_available).execute_query(sql + own_limit, limit=limit)

    values = list(result["results"][0].values())
    assert values == [Decimal("1.50"), datetime.date(2026, 1, 2), None, "a", b"\xff"]
    assert [type(value) for value in values] == [Decimal, datetime.date, type(None), str, bytes]


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_caches")
async def test_ask_returns_the_three_values(mysql_available: str, fake_openai: FakeOpenAI) -> None:
    fake_openai.sql = THREE_TOTALS
    nlp = await nlp2sql.connect(mysql_available, provider=ProviderConfig(provider="openai", api_key="sk-test"))

    for max_rows in (1000, None):
        result = await nlp.ask("The totals of the orders", validate=True, max_rows=max_rows)

        assert result.is_valid, result.validation
        assert result.columns == ["total", "total_2", "total_3"]
        assert result.rows == [{"total": 78, "total_2": 45, "total_3": 12}]


def test_mcp_tools_return_the_three_values(mysql_available: str, fake_openai: FakeOpenAI, tmp_path: Path) -> None:
    fake_openai.sql = THREE_TOTALS

    results = call_tools(
        {
            "run_sql": ("run_sql", {"sql": THREE_TOTALS}),
            "ask_database": ("ask_database", {"question": "The totals of the orders", "execute": True}),
        },
        cwd=tmp_path,
        env={
            "NLP2SQL_DEFAULT_DB_URL": mysql_available,
            "NLP2SQL_LLM_BASE_URL": fake_openai.base_url,
            "NLP2SQL_EMBEDDINGS_DIR": str(tmp_path / "embeddings"),
            "NLP2SQL_EXAMPLES_DIR": str(tmp_path / "examples"),
        },
        # No embedding model, installed or not: the schema fits in the prompt without one
        setup='import sys; sys.modules["sentence_transformers"] = None',
    )

    assert results["run_sql"]["columns"] == ["total", "total_2", "total_3"]
    for tool in ("run_sql", "ask_database"):
        # A SUM is a DECIMAL, which the tools write as text
        assert results[tool]["results"] == [{"total": "78", "total_2": "45", "total_3": 12}], tool
