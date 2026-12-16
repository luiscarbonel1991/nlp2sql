"""The PostgreSQL repository reads at most the row cap plus one row (#160).

Before, a LIMIT anywhere in the SQL (in a CTE, LIMIT ALL, or one larger than the cap)
made execute_query() read the whole result with fetchall(), FETCH FIRST got a LIMIT after
it (a syntax error) and EXPLAIN a LIMIT that changed the plan, and nothing said that a
result was cut. The queries read generate_series and docker/init-schema.sql's users.
"""

import time

import psycopg2
import pytest
from fakes.fake_openai import FakeOpenAI

import nlp2sql
from nlp2sql import ProviderConfig
from nlp2sql.adapters._psycopg2_rows import read_rows
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.core.row_limit import MAX_ROWS_CEILING
from nlp2sql.exceptions import SchemaException

pytestmark = pytest.mark.integration

BASE = "SELECT g FROM generate_series(1, 2500) AS g ORDER BY g"
TOP_N = "SELECT g FROM generate_series(1, 2500) AS g ORDER BY g DESC"
# The name of a column, to find the query among the server's sessions
MARKER = "nlp2sql_cut_probe"
# The 8 users of docker/init-schema.sql, three times over: 512 rows
USERS_CUBED = (
    "SELECT u1.id AS a, u2.id AS b, u3.id AS c FROM users u1 CROSS JOIN users u2 CROSS JOIN users u3 ORDER BY a, b, c"
)


@pytest.fixture
def check_misses_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    def accept(sql: str, *, dialect: object = None) -> tuple[bool, str]:
        return True, ""

    monkeypatch.setattr("nlp2sql.adapters.postgres_repository.is_safe_query", accept)


@pytest.mark.asyncio
async def test_a_query_without_a_limit_is_cut_at_the_cap(postgres_available: str) -> None:
    result = await PostgreSQLRepository(postgres_available).execute_query(BASE, limit=1000)

    assert result["row_count"] == 1000  # noqa: PLR2004
    assert result["results"][-1] == {"g": 1000}
    assert (result["truncated"], result["row_limit"]) == (True, 1000)
    assert result["executed_sql"] == f"{BASE} LIMIT 1001"


@pytest.mark.asyncio
async def test_no_cap_runs_the_sql_as_written(postgres_available: str) -> None:
    sql = f"{BASE}; -- every row"

    result = await PostgreSQLRepository(postgres_available).execute_query(sql, limit=None)

    assert (result["row_count"], result["truncated"], result["row_limit"]) == (2500, False, None)
    assert result["executed_sql"] == sql


@pytest.mark.asyncio
async def test_the_limit_of_the_question_is_kept(postgres_available: str) -> None:
    sql = f"{BASE} LIMIT 10"

    result = await PostgreSQLRepository(postgres_available).execute_query(sql, limit=1000)

    assert (result["row_count"], result["truncated"]) == (10, False)
    assert result["executed_sql"] == sql


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        pytest.param(f"{TOP_N} LIMIT 5", [2500, 2499, 2498, 2497, 2496], id="limit"),
        pytest.param(f"{TOP_N} OFFSET 10 ROWS FETCH FIRST 3 ROWS ONLY", [2490, 2489, 2488], id="offset-fetch-first"),
        pytest.param(f"{TOP_N} LIMIT 1000", list(range(2500, 1500, -1)), id="limit-of-the-cap"),
    ],
)
async def test_a_top_n_query_with_its_own_small_limit_is_read_on_a_client_cursor(
    postgres_available: str, monkeypatch: pytest.MonkeyPatch, sql: str, expected: list[int]
) -> None:
    # Its LIMIT, at most the cap, bounds the result: no named cursor, so PostgreSQL can plan it in parallel
    cursors: list[bool] = []

    def record(conn: object, query: str, cap: int | None, *, server_side: bool) -> tuple:
        cursors.append(server_side)
        return read_rows(conn, query, cap, server_side=server_side)

    monkeypatch.setattr("nlp2sql.adapters.postgres_repository.read_rows", record)

    result = await PostgreSQLRepository(postgres_available).execute_query(sql, limit=1000)

    assert [row["g"] for row in result["results"]] == expected
    assert (result["truncated"], result["row_limit"]) == (False, 1000)
    assert result["executed_sql"] == sql
    assert cursors == [False]


@pytest.mark.asyncio
async def test_a_limit_with_more_digits_than_int_reads_gets_the_servers_error(postgres_available: str) -> None:
    # 5001 digits, more than int() reads by default: the server says why, not a ValueError
    with pytest.raises(SchemaException, match="bigint out of range"):
        await PostgreSQLRepository(postgres_available).execute_query(f"{BASE} LIMIT 1{'0' * 5000}", limit=1000)


@pytest.mark.asyncio
async def test_a_limit_only_in_a_cte_does_not_turn_the_cap_off(postgres_available: str) -> None:
    sql = (
        "WITH firsts AS (SELECT g FROM generate_series(1, 2500) AS g ORDER BY g LIMIT 2000) "
        "SELECT g FROM firsts ORDER BY g"
    )

    result = await PostgreSQLRepository(postgres_available).execute_query(sql, limit=1000)

    assert (result["row_count"], result["truncated"]) == (1000, True)
    assert result["executed_sql"] == f"{sql} LIMIT 1001"


@pytest.mark.asyncio
async def test_a_limit_larger_than_the_cap_is_cut_while_reading(postgres_available: str) -> None:
    sql = f"{BASE} LIMIT 2000"

    result = await PostgreSQLRepository(postgres_available).execute_query(sql, limit=1000)

    assert (result["row_count"], result["truncated"]) == (1000, True)
    assert result["results"][-1] == {"g": 1000}
    assert result["executed_sql"] == sql


@pytest.mark.asyncio
@pytest.mark.parametrize(("rows", "count", "truncated"), [(1500, 1000, True), (5, 5, False)])
async def test_fetch_first_is_kept(postgres_available: str, rows: int, count: int, truncated: bool) -> None:
    # A LIMIT after FETCH FIRST was a syntax error
    sql = f"{BASE} FETCH FIRST {rows} ROWS ONLY"

    result = await PostgreSQLRepository(postgres_available).execute_query(sql, limit=1000)

    assert (result["row_count"], result["truncated"]) == (count, truncated)
    assert result["executed_sql"] == sql


@pytest.mark.asyncio
async def test_a_result_of_exactly_the_cap_is_not_truncated(postgres_available: str) -> None:
    sql = "SELECT g FROM generate_series(1, 1000) AS g"

    result = await PostgreSQLRepository(postgres_available).execute_query(sql, limit=1000)

    assert (result["row_count"], result["truncated"]) == (1000, False)


@pytest.mark.asyncio
async def test_the_rest_of_a_huge_result_is_never_read(postgres_available: str) -> None:
    # 100 million rows, which fetchall() could not hold; LIMIT ALL keeps nlp2sql's LIMIT out
    sql = f"SELECT generate_series(1, 100000000) AS {MARKER} LIMIT ALL"
    started = time.monotonic()

    result = await PostgreSQLRepository(postgres_available).execute_query(sql, limit=1000, timeout_seconds=20)

    assert time.monotonic() - started < 5  # noqa: PLR2004
    assert (result["row_count"], result["truncated"]) == (1000, True)
    assert result["executed_sql"] == sql
    # Closing the connection ended the query
    with psycopg2.connect(postgres_available) as conn, conn.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE query LIKE %s AND pid <> pg_backend_pid()",
            (f"%{MARKER}%",),
        )
        assert cursor.fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [2**31, MAX_ROWS_CEILING], ids=["above-one-fetch", "ceiling"])
async def test_the_largest_caps_work(postgres_available: str, limit: int) -> None:
    repository = PostgreSQLRepository(postgres_available)

    # Appended: LIMIT 9223372036854775807 is the largest bigint
    appended = await repository.execute_query(BASE, limit=limit)
    # Not appended: one FETCH FORWARD of 2147483647 rows, the most PostgreSQL takes
    kept = await repository.execute_query(f"{BASE} LIMIT ALL", limit=limit)

    assert appended["executed_sql"] == f"{BASE} LIMIT {limit + 1}"
    assert (appended["row_count"], appended["truncated"]) == (2500, False)
    assert (kept["row_count"], kept["truncated"]) == (2500, False)


@pytest.mark.asyncio
async def test_percent_signs_stay_sql_on_the_server_side_cursor(postgres_available: str) -> None:
    sql = "SELECT '50%' AS pct, 'a%sb' AS fmt FROM generate_series(1, 3) LIMIT 2"

    result = await PostgreSQLRepository(postgres_available).execute_query(sql, limit=1)

    assert result["results"] == [{"pct": "50%", "fmt": "a%sb"}]
    assert result["truncated"] is True


@pytest.mark.asyncio
async def test_explain_runs_unchanged(postgres_available: str) -> None:
    # It cannot run on a server-side cursor, and a LIMIT would explain another plan
    sql = "EXPLAIN SELECT * FROM users"

    result = await PostgreSQLRepository(postgres_available).execute_query(sql, limit=1000)

    assert result["executed_sql"] == sql
    assert result["columns"] == ["QUERY PLAN"]
    assert "Limit" not in result["results"][0]["QUERY PLAN"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("check_misses_everything")
async def test_the_statement_timeout_still_stops_a_query_on_the_server_side_cursor(postgres_available: str) -> None:
    # Its own LIMIT keeps nlp2sql's out: the query runs at the first FETCH
    with pytest.raises(SchemaException, match=r"^Query execution failed: cancelled after 1 s \(statement timeout\)"):
        await PostgreSQLRepository(postgres_available).execute_query("SELECT pg_sleep(5) LIMIT ALL", timeout_seconds=1)


@pytest.mark.asyncio
@pytest.mark.usefixtures("check_misses_everything")
async def test_the_server_side_cursor_cannot_write(postgres_available: str) -> None:
    def position() -> int:
        with psycopg2.connect(postgres_available) as conn, conn.cursor() as cursor:
            cursor.execute("SELECT last_value FROM users_id_seq")
            return cursor.fetchone()[0]

    before = position()

    with pytest.raises(SchemaException, match="read-only transaction"):
        await PostgreSQLRepository(postgres_available).execute_query("SELECT nextval('users_id_seq') LIMIT ALL")

    assert position() == before


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_caches")
async def test_ask_keeps_max_rows_and_says_it_cut(postgres_available: str, fake_openai: FakeOpenAI) -> None:
    fake_openai.sql = USERS_CUBED
    nlp = await nlp2sql.connect(
        postgres_available, provider=ProviderConfig(provider="openai", api_key="sk-test"), max_rows=100
    )

    cut = await nlp.ask("Every triple of users", validate=True)
    every_row = await nlp.ask("Every triple of users", validate=True, max_rows=None)

    assert (len(cut.rows), cut.truncated, cut.row_limit) == (100, True, 100)
    assert cut.rows[-1] == {"a": 2, "b": 5, "c": 4}
    # The model's SQL, and the SQL that ran with the LIMIT nlp2sql added
    assert cut.sql == USERS_CUBED
    assert cut.metadata["execution_validation"]["result"]["executed_sql"] == f"{USERS_CUBED} LIMIT 101"
    assert (len(every_row.rows), every_row.truncated, every_row.row_limit) == (512, False, None)
    assert every_row.metadata["execution_validation"]["result"]["executed_sql"] == USERS_CUBED


@pytest.mark.asyncio
async def test_a_failed_query_carries_the_sql_that_ran(postgres_available: str) -> None:
    with pytest.raises(SchemaException, match="no_such_column") as raised:
        await PostgreSQLRepository(postgres_available).execute_query("SELECT no_such_column FROM users")

    assert raised.value.details == {"executed_sql": "SELECT no_such_column FROM users LIMIT 1001"}
