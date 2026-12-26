"""Two columns of a result with the same name both keep their value (#187).

``SELECT COUNT(*), COUNT(DISTINCT user_id) FROM orders`` has two columns called ``count`` on
PostgreSQL, and its rows, dicts made by column name, held only the last value, while
``columns`` named both. Now each column has its own key, ``count`` and ``count_2``. The
databases here are fakes; the same runs on the three servers in
tests/test_repeated_columns_against_postgres.py and
tests/test_repeated_columns_against_mysql_servers.py.
"""

import itertools
import time
from pathlib import Path

import psycopg2
import pytest
from fakes.fake_openai import FakeOpenAI
from fakes.fake_postgres import FakePostgres
from fakes.mcp_tools import call_tools
from test_mysql_repository import URL as MYSQL_URL
from test_mysql_repository import FakeDriver

from nlp2sql.adapters import mysql_repository
from nlp2sql.adapters.mysql_repository import MySQLRepository
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.adapters.redshift_adapter import RedshiftRepository
from nlp2sql.core.result_columns import unique_column_names

SQL = "SELECT COUNT(*), COUNT(DISTINCT user_id) FROM orders"
TWO_COUNTS = [("count", 12), ("count", 7)]

REPOSITORIES = [
    pytest.param(PostgreSQLRepository, "postgresql://reader:secret@db.example.com/shop", id="postgres"),
    pytest.param(RedshiftRepository, "redshift://reader:secret@cluster.example.com:5439/dwh", id="redshift"),
]
# The row cap as LIMIT 1001 on a client cursor, on PostgreSQL's server-side cursor, and none
READS = [
    pytest.param(SQL, 1000, id="cap"),
    pytest.param(f"{SQL} LIMIT ALL", 1000, id="own-limit"),
    pytest.param(SQL, None, id="no-cap"),
]


# ── The names ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("names", "unique"),
    [
        pytest.param([], [], id="no-columns"),
        pytest.param(["id", "name"], ["id", "name"], id="nothing-repeats"),
        pytest.param(["count", "count"], ["count", "count_2"], id="two"),
        pytest.param(["a", "b", "a", "b", "a"], ["a", "b", "a_2", "b_2", "a_3"], id="two-names"),
        # A name the SQL gives is kept, wherever its column is
        pytest.param(["n", "n", "n_2", "n"], ["n", "n_3", "n_2", "n_4"], id="a-later-n_2"),
        pytest.param(["n_2", "n", "n"], ["n_2", "n", "n_3"], id="an-earlier-n_2"),
        pytest.param(["n", "n_2", "n", "n_2"], ["n", "n_2", "n_3", "n_2_2"], id="n_2-repeats-too"),
        pytest.param(["n", "n", "n_3", "n", "n_5"], ["n", "n_2", "n_3", "n_4", "n_5"], id="gaps"),
        # Two keys of a dict, and two columns of a PostgreSQL table
        pytest.param(["id", "ID", "id"], ["id", "ID", "id_2"], id="case"),
        pytest.param(["", "", ""], ["", "_2", "_3"], id="empty"),
        pytest.param(["?column?", "?column?"], ["?column?", "?column?_2"], id="postgres-no-name"),
        pytest.param(["año", "año"], ["año", "año_2"], id="not-ascii"),
    ],
)
def test_every_column_gets_a_name_of_its_own(names: list[str], unique: list[str]) -> None:
    given = list(names)

    assert unique_column_names(names) == unique
    assert names == given


def test_no_list_of_names_gives_a_key_twice() -> None:
    # Every list of up to 6 of these names, whose numbered forms can meet
    for length in range(7):
        for names in itertools.product(["a", "a_2", "a_3", "a_2_2", ""], repeat=length):
            unique = unique_column_names(names)

            assert len(set(unique)) == length, names
            # The first column of each name keeps it
            assert [unique[names.index(name)] for name in set(names)] == list(set(names)), names


def test_thousands_of_equal_names_are_numbered_at_once() -> None:
    # More columns than PostgreSQL returns (1664) or a MySQL table can have (4096). The names n_2
    # to n_4097 are taken: a search that starts again at 2 for each column would try 25 million
    names = ["n"] * 4096 + [f"n_{number}" for number in range(2, 4098)]
    started = time.perf_counter()

    unique = unique_column_names(names)

    assert time.perf_counter() - started < 1
    assert len(set(unique)) == len(names)
    assert unique[4096:] == names[4096:]
    assert unique[:3] == ["n", "n_4098", "n_4099"]


# ── The repositories ───────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository_class", "url"), REPOSITORIES)
@pytest.mark.parametrize(("sql", "limit"), READS)
async def test_postgres_and_redshift_keep_both_values(
    monkeypatch: pytest.MonkeyPatch, repository_class: type, url: str, sql: str, limit: int | None
) -> None:
    monkeypatch.setattr(psycopg2, "connect", FakePostgres(rows=[TWO_COUNTS]).connect)
    repository = repository_class(url)
    repository._initialized = True

    result = await repository.execute_query(sql, limit=limit)

    assert result["columns"] == ["count", "count_2"]
    assert result["results"] == [{"count": 12, "count_2": 7}]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1000, None], ids=["cap", "no-cap"])
async def test_mysql_keeps_three_values(monkeypatch: pytest.MonkeyPatch, limit: int | None) -> None:
    driver = FakeDriver()
    driver.rows = [[("total", 78), ("total", 45), ("total", 12)]]
    monkeypatch.setattr(mysql_repository, "_load_driver", lambda: driver)

    result = await MySQLRepository(MYSQL_URL).execute_query("SELECT 78 AS total, 45 AS total, 12 AS total", limit=limit)

    assert result["columns"] == ["total", "total_2", "total_3"]
    assert result["results"] == [{"total": 78, "total_2": 45, "total_3": 12}]


# ── The MCP tools ──────────────────────────────────────────────────────────

SETUP = f"""
import sys
sys.modules["sentence_transformers"] = None
from fakes.fake_postgres import FakePostgres
FakePostgres(tables={{"public": ["orders"]}}, rows=[{TWO_COUNTS}]).install()
"""


def test_mcp_tools_return_both_values(fake_openai: FakeOpenAI, tmp_path: Path) -> None:
    fake_openai.sql = SQL

    results = call_tools(
        {
            "run_sql": ("run_sql", {"sql": SQL}),
            "ask_database": ("ask_database", {"question": "How many orders and users?", "execute": True}),
        },
        cwd=tmp_path,
        env={
            # Never reached: psycopg2.connect is the fake's, and port 1 refuses a connection
            "NLP2SQL_DEFAULT_DB_URL": "postgresql://reader:s3cret@127.0.0.1:1/shop",
            "NLP2SQL_LLM_BASE_URL": fake_openai.base_url,
            "NLP2SQL_EMBEDDINGS_DIR": str(tmp_path / "embeddings"),
            "NLP2SQL_EXAMPLES_DIR": str(tmp_path / "examples"),
        },
        setup=SETUP,
    )

    assert results["run_sql"]["columns"] == ["count", "count_2"]
    for tool in ("run_sql", "ask_database"):
        assert results[tool]["results"] == [{"count": 12, "count_2": 7}], tool
