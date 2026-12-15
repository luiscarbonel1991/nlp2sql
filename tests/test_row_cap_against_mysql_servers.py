"""The MySQL repository reads at most the row cap plus one row, on MySQL 8.4 and MariaDB 11.4 (#160).

Before, a LIMIT anywhere in the SQL (in a CTE, LIMIT a, b, or one larger than the cap)
made execute_query() read the whole result with fetchall(), and nothing said that a
result was cut. The queries need no table: a recursive CTE counts to 50, which stays
under the servers' recursion limit of 1000.
"""

import time
from urllib.parse import urlsplit

import pytest
from fakes.fake_openai import FakeOpenAI

pymysql = pytest.importorskip("pymysql")

import nlp2sql  # noqa: E402 - after the driver check
from nlp2sql import ProviderConfig  # noqa: E402
from nlp2sql.adapters.mysql_repository import MySQLRepository  # noqa: E402
from nlp2sql.exceptions import SchemaException  # noqa: E402

pytestmark = pytest.mark.integration

DIGITS = "WITH RECURSIVE d(n) AS (SELECT 0 UNION ALL SELECT n + 1 FROM d WHERE n < 49)"
# 2,500 rows, 1 to 2500
BASE = f"{DIGITS} SELECT a.n * 50 + b.n + 1 AS g FROM d AS a CROSS JOIN d AS b ORDER BY g"  # noqa: S608 - fixed SQL
# The name of a column, to find the query among the server's sessions
MARKER = "nlp2sql_cut_probe"
# 312.5 million rows; the query's own LIMIT, the largest MySQL takes, keeps nlp2sql's out
HUGE = f"{DIGITS} SELECT a.n AS {MARKER} FROM d a, d b, d c, d e, d f LIMIT 18446744073709551615"  # noqa: S608
# MySQL and MariaDB end a # comment at a line feed only: after the lone carriage return,
# the WHERE, and a LIMIT appended to it, are part of the comment. 312.5 million rows.
CARRIAGE_RETURN = f"{DIGITS} SELECT a.n AS {MARKER} FROM d a, d b, d c, d e, d f # every row\r WHERE 1 = 1"  # noqa: S608
# The 8 users of docker/mysql/init-schema.sql, three times over: 512 rows
USERS_CUBED = (
    "SELECT u1.id AS a, u2.id AS b, u3.id AS c FROM users u1 CROSS JOIN users u2 CROSS JOIN users u3 ORDER BY a, b, c"
)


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


@pytest.mark.asyncio
async def test_code_after_a_carriage_return_in_a_comment_gets_no_limit(mysql_available: str) -> None:
    started = time.monotonic()

    result = await MySQLRepository(mysql_available).execute_query(CARRIAGE_RETURN, limit=1000, timeout_seconds=20)

    # Before, the LIMIT went into the comment, and closing the cursor read every row left
    # until the statement timeout stopped the query
    assert time.monotonic() - started < 5  # noqa: PLR2004
    assert (result["row_count"], result["truncated"]) == (1000, True)
    assert result["executed_sql"] == CARRIAGE_RETURN
    time.sleep(1)
    assert _sessions_running(mysql_available, MARKER) == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_caches")
async def test_ask_keeps_max_rows_and_says_it_cut(mysql_available: str, fake_openai: FakeOpenAI) -> None:
    fake_openai.sql = USERS_CUBED
    nlp = await nlp2sql.connect(
        mysql_available, provider=ProviderConfig(provider="openai", api_key="sk-test"), max_rows=100
    )

    cut = await nlp.ask("Every triple of users", validate=True)
    every_row = await nlp.ask("Every triple of users", validate=True, max_rows=None)

    assert (len(cut.rows), cut.truncated, cut.row_limit) == (100, True, 100)
    assert cut.sql == USERS_CUBED
    assert cut.metadata["execution_validation"]["result"]["executed_sql"] == f"{USERS_CUBED} LIMIT 101"
    assert (len(every_row.rows), every_row.truncated, every_row.row_limit) == (512, False, None)


@pytest.mark.asyncio
async def test_a_failed_query_carries_the_sql_that_ran(mysql_available: str) -> None:
    with pytest.raises(SchemaException, match="no_such_column") as raised:
        await MySQLRepository(mysql_available).execute_query("SELECT no_such_column FROM users")

    assert raised.value.details == {"executed_sql": "SELECT no_such_column FROM users LIMIT 1001"}
