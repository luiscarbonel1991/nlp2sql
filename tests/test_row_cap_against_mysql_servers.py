"""The MySQL repository reads at most the row cap plus one row, on MySQL 8.4 and MariaDB 11.4 (#160).

Before, a LIMIT anywhere in the SQL (in a CTE, LIMIT a, b, or one larger than the cap)
made execute_query() read the whole result with fetchall(), and nothing said that a
result was cut. The queries need no table: a recursive CTE counts to 50, which stays
under the servers' recursion limit of 1000.
"""

import time
from urllib.parse import urlsplit

import pytest

pymysql = pytest.importorskip("pymysql")

from nlp2sql.adapters.mysql_repository import MySQLRepository  # noqa: E402 - after the driver check

pytestmark = pytest.mark.integration

DIGITS = "WITH RECURSIVE d(n) AS (SELECT 0 UNION ALL SELECT n + 1 FROM d WHERE n < 49)"
# 2,500 rows, 1 to 2500
BASE = f"{DIGITS} SELECT a.n * 50 + b.n + 1 AS g FROM d AS a CROSS JOIN d AS b ORDER BY g"  # noqa: S608 - fixed SQL
# The name of a column, to find the query among the server's sessions
MARKER = "nlp2sql_cut_probe"
# 312.5 million rows; the query's own LIMIT, the largest MySQL takes, keeps nlp2sql's out
HUGE = f"{DIGITS} SELECT a.n AS {MARKER} FROM d a, d b, d c, d e, d f LIMIT 18446744073709551615"  # noqa: S608


def _is_mariadb(url: str) -> bool:
    return url.startswith("mariadb://")


@pytest.mark.asyncio
async def test_a_query_without_a_limit_is_cut_at_the_cap(mysql_available: str) -> None:
    result = await MySQLRepository(mysql_available).execute_query(BASE, limit=1000)

    assert result["row_count"] == 1000  # noqa: PLR2004
    assert result["results"][-1] == {"g": 1000}
    assert (result["truncated"], result["row_limit"]) == (True, 1000)
    assert result["executed_sql"] == f"{BASE} LIMIT 1001"


@pytest.mark.asyncio
async def test_no_cap_runs_the_sql_as_written(mysql_available: str) -> None:
    result = await MySQLRepository(mysql_available).execute_query(BASE, limit=None)

    assert (result["row_count"], result["truncated"], result["row_limit"]) == (2500, False, None)
    assert result["executed_sql"] == BASE


@pytest.mark.asyncio
async def test_the_limit_of_the_question_is_kept(mysql_available: str) -> None:
    sql = f"{BASE} LIMIT 10"

    result = await MySQLRepository(mysql_available).execute_query(sql, limit=1000)

    assert (result["row_count"], result["truncated"]) == (10, False)
    assert result["executed_sql"] == sql


@pytest.mark.asyncio
async def test_a_limit_only_in_a_cte_does_not_turn_the_cap_off(mysql_available: str) -> None:
    firsts = "SELECT a.n * 50 + b.n + 1 AS g FROM d AS a CROSS JOIN d AS b ORDER BY g LIMIT 2000"
    sql = f"{DIGITS}, firsts AS ({firsts}) SELECT g FROM firsts ORDER BY g"  # noqa: S608 - fixed SQL

    result = await MySQLRepository(mysql_available).execute_query(sql, limit=1000)

    assert (result["row_count"], result["truncated"]) == (1000, True)
    assert result["executed_sql"] == f"{sql} LIMIT 1001"


@pytest.mark.asyncio
async def test_an_offset_and_a_larger_count_are_cut_while_reading(mysql_available: str) -> None:
    sql = f"{BASE} LIMIT 2, 1500"

    result = await MySQLRepository(mysql_available).execute_query(sql, limit=1000)

    assert (result["row_count"], result["truncated"]) == (1000, True)
    assert result["results"][0] == {"g": 3}
    assert result["executed_sql"] == sql


@pytest.mark.asyncio
async def test_fetch_first_is_kept_on_mariadb(mysql_available: str) -> None:
    if not _is_mariadb(mysql_available):
        pytest.skip("MySQL has no FETCH FIRST")
    sql = f"{BASE} FETCH FIRST 1500 ROWS ONLY"

    result = await MySQLRepository(mysql_available).execute_query(sql, limit=1000)

    assert (result["row_count"], result["truncated"]) == (1000, True)
    assert result["executed_sql"] == sql


@pytest.mark.asyncio
async def test_a_result_of_exactly_the_cap_is_not_truncated(mysql_available: str) -> None:
    sql = f"{BASE} LIMIT 1000"

    result = await MySQLRepository(mysql_available).execute_query(sql, limit=1000)

    assert (result["row_count"], result["truncated"]) == (1000, False)


@pytest.mark.asyncio
async def test_no_rows(mysql_available: str) -> None:
    sql = f"{DIGITS} SELECT n FROM d WHERE n < 0"  # noqa: S608 - fixed SQL

    result = await MySQLRepository(mysql_available).execute_query(sql)

    assert (result["results"], result["truncated"]) == ([], False)
    assert result["columns"] == ["n"]


def _sessions_running(url: str, marker: str) -> int:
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
            cursor.execute(
                "SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE INFO LIKE %s AND ID <> CONNECTION_ID()",
                (f"%{marker}%",),
            )
            return cursor.fetchone()[0]
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_the_rest_of_a_huge_result_is_never_read(mysql_available: str) -> None:
    started = time.monotonic()

    result = await MySQLRepository(mysql_available).execute_query(HUGE, limit=1000, timeout_seconds=20)

    assert time.monotonic() - started < 5  # noqa: PLR2004
    assert (result["row_count"], result["truncated"]) == (1000, True)
    assert result["executed_sql"] == HUGE
    # The server stops the query at its next write to the closed connection
    time.sleep(1)
    assert _sessions_running(mysql_available, MARKER) == 0
