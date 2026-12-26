"""PostgreSQL and Redshift read at most the row cap plus one row of a query (#160).

Before, execute_query() fetched the whole result with fetchall() whenever the word LIMIT
was anywhere in the SQL, and returned no sign of a cut. The database is
tests/fakes/fake_postgres.py, which records the cursors and the fetches;
tests/test_row_cap_against_postgres.py runs the same against PostgreSQL.
"""

import psycopg2
import pytest
from fakes.fake_postgres import FakePostgres

from nlp2sql.adapters._psycopg2_rows import CURSOR_NAME, read_rows
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.adapters.redshift_adapter import RedshiftRepository
from nlp2sql.exceptions import SchemaException, SecurityException

ROWS = [{"g": g} for g in range(1, 2501)]
BASE = "SELECT g FROM events ORDER BY g"

REPOSITORIES = [
    pytest.param(PostgreSQLRepository, "postgresql://reader:secret@db.example.com/shop", id="postgres"),
    pytest.param(RedshiftRepository, "redshift://reader:secret@cluster.example.com:5439/dwh", id="redshift"),
]


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> FakePostgres:
    fake = FakePostgres(rows=ROWS)
    monkeypatch.setattr(psycopg2, "connect", fake.connect)
    return fake


def _repository(repository_class: type, url: str) -> PostgreSQLRepository | RedshiftRepository:
    repository = repository_class(url)
    repository._initialized = True
    return repository


def _query_cursor(database: FakePostgres) -> str | None:
    """The name of the cursor of the query: the last one opened, after the session's settings."""
    return database.cursor_names[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository_class", "url"), REPOSITORIES)
async def test_the_appended_limit_is_read_on_a_client_cursor(
    database: FakePostgres, repository_class: type, url: str
) -> None:
    result = await _repository(repository_class, url).execute_query(BASE, limit=1000)

    assert result["executed_sql"] == f"{BASE} LIMIT 1001"
    assert database.statements[-1] == f"{BASE} LIMIT 1001"
    assert result["results"] == ROWS[:1000]
    assert result["columns"] == ["g"]
    assert (result["row_count"], result["truncated"], result["row_limit"]) == (1000, True, 1000)
    # LIMIT 1001 bounds the result, so a client cursor keeps PostgreSQL's parallel plans
    assert _query_cursor(database) is None
    assert database.fetches == [1001]


@pytest.mark.asyncio
async def test_postgres_reads_sql_with_its_own_limit_on_a_server_side_cursor(database: FakePostgres) -> None:
    sql = f"{BASE} LIMIT 3000000"

    result = await _repository(PostgreSQLRepository, "postgresql://r:s@db.example.com/shop").execute_query(
        sql, limit=1000
    )

    assert result["executed_sql"] == sql
    assert (result["row_count"], result["truncated"]) == (1000, True)
    # The 1499 rows left are never fetched
    assert _query_cursor(database) == CURSOR_NAME
    assert database.fetches == [1001]
    # A named cursor has its columns only after the first fetch
    assert result["columns"] == ["g"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sql", "cursor"),
    [
        pytest.param(f"{BASE} LIMIT 10", None, id="limit-below-the-cap"),
        pytest.param(f"{BASE} LIMIT 1000", None, id="limit-of-the-cap"),
        pytest.param(f"{BASE} limit 5 /* top 5 */ offset 2000;", None, id="limit-offset"),
        pytest.param(f"{BASE} OFFSET 2 ROWS FETCH FIRST 5 ROWS ONLY", None, id="offset-fetch-first"),
        pytest.param(f"{BASE} LIMIT 1001", CURSOR_NAME, id="limit-above-the-cap"),
        pytest.param(f"{BASE} LIMIT 3000000", CURSOR_NAME, id="large-limit"),
        pytest.param(f"{BASE} LIMIT ALL", CURSOR_NAME, id="limit-all"),
        pytest.param(f"{BASE} FETCH FIRST 5 ROWS WITH TIES", CURSOR_NAME, id="fetch-with-ties"),
        pytest.param(f"{BASE} LIMIT 10 + 1", CURSOR_NAME, id="limit-expression"),
        # More digits than int() reads: the server, not a ValueError, says it is out of range
        pytest.param(f"{BASE} LIMIT 1{'0' * 5000}", CURSOR_NAME, id="limit-longer-than-int-reads"),
        pytest.param("SELECT g FROM (SELECT g FROM events LIMIT 10) s ORDER BY g OFFSET 1", CURSOR_NAME, id="offset"),
    ],
)
async def test_postgres_reads_its_own_limit_at_or_below_the_cap_on_a_client_cursor(
    database: FakePostgres, sql: str, cursor: str | None
) -> None:
    # An outer LIMIT of at most the cap bounds the result as the appended one would, so a
    # client cursor keeps PostgreSQL's parallel plans. Any other LIMIT of the SQL's own is
    # read through a named cursor, which PostgreSQL never plans in parallel
    result = await _repository(PostgreSQLRepository, "postgresql://r:s@db.example.com/shop").execute_query(
        sql, limit=1000
    )

    # The SQL the model wrote is never rewritten, and the cut on read stays at cap + 1
    assert result["executed_sql"] == sql
    assert database.statements[-1] == sql
    assert _query_cursor(database) == cursor
    assert database.fetches == [1001]


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [f"{BASE} LIMIT 10", f"{BASE} LIMIT ALL"], ids=["small-limit", "limit-all"])
async def test_postgres_reads_every_row_on_a_client_cursor_without_a_cap(database: FakePostgres, sql: str) -> None:
    result = await _repository(PostgreSQLRepository, "postgresql://r:s@db.example.com/shop").execute_query(
        sql, limit=None
    )

    assert result["executed_sql"] == sql
    assert _query_cursor(database) is None
    assert database.fetches == ["all"]


@pytest.mark.asyncio
async def test_postgres_compares_its_own_limit_with_the_cap_of_the_call(database: FakePostgres) -> None:
    repository = _repository(PostgreSQLRepository, "postgresql://r:s@db.example.com/shop")

    await repository.execute_query(f"{BASE} LIMIT 10", limit=10)
    at_the_cap = _query_cursor(database)
    await repository.execute_query(f"{BASE} LIMIT 10", limit=9)

    assert (at_the_cap, _query_cursor(database)) == (None, CURSOR_NAME)


@pytest.mark.asyncio
async def test_redshift_never_uses_a_server_side_cursor(database: FakePostgres) -> None:
    # DECLARE ... WITHOUT HOLD, cursor materialization and single-node FETCH limits are
    # untested on a Redshift cluster: SQL with its own LIMIT is cut after a client fetch
    sql = f"{BASE} LIMIT 3000000"

    result = await _repository(RedshiftRepository, "redshift://r:s@cluster.example.com:5439/dwh").execute_query(
        sql, limit=1000
    )

    assert result["executed_sql"] == sql
    assert (result["row_count"], result["truncated"]) == (1000, True)
    assert set(database.cursor_names) == {None}


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository_class", "url"), REPOSITORIES)
async def test_fetch_first_is_kept(database: FakePostgres, repository_class: type, url: str) -> None:
    sql = f"{BASE} FETCH FIRST 1500 ROWS ONLY"

    result = await _repository(repository_class, url).execute_query(sql, limit=1000)

    assert result["executed_sql"] == sql
    assert (result["row_count"], result["truncated"]) == (1000, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository_class", "url"), REPOSITORIES)
async def test_explain_runs_unchanged_on_a_client_cursor(
    database: FakePostgres, repository_class: type, url: str
) -> None:
    # PostgreSQL cannot DECLARE an EXPLAIN, and a LIMIT would explain another plan
    sql = "EXPLAIN SELECT * FROM events"

    result = await _repository(repository_class, url).execute_query(sql, limit=1000)

    assert result["executed_sql"] == sql
    assert _query_cursor(database) is None
    assert database.fetches == [1001]


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository_class", "url"), REPOSITORIES)
async def test_no_cap_runs_the_sql_unchanged_and_reads_every_row(
    database: FakePostgres, repository_class: type, url: str
) -> None:
    sql = f"{BASE}; -- every row"

    result = await _repository(repository_class, url).execute_query(sql, limit=None)

    assert result["executed_sql"] == sql
    assert database.statements[-1] == sql
    assert (result["row_count"], result["truncated"], result["row_limit"]) == (2500, False, None)
    assert _query_cursor(database) is None
    assert database.fetches == ["all"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository_class", "url"), REPOSITORIES)
async def test_a_result_of_exactly_the_cap_is_not_truncated(
    database: FakePostgres, repository_class: type, url: str
) -> None:
    database.rows = ROWS[:1000]

    result = await _repository(repository_class, url).execute_query(BASE, limit=1000)

    assert (result["row_count"], result["truncated"]) == (1000, False)


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository_class", "url"), REPOSITORIES)
async def test_the_default_cap_is_1000_rows(database: FakePostgres, repository_class: type, url: str) -> None:
    result = await _repository(repository_class, url).execute_query(BASE)

    assert (result["row_count"], result["truncated"], result["row_limit"]) == (1000, True, 1000)


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository_class", "url"), REPOSITORIES)
@pytest.mark.parametrize(("limit", "error"), [(0, ValueError), (-5, ValueError), (True, TypeError), ("100", TypeError)])
async def test_a_limit_below_1_or_not_a_number_is_refused_before_connecting(
    database: FakePostgres, repository_class: type, url: str, limit: object, error: type[Exception]
) -> None:
    # Before, 0 returned no rows and a negative limit was a database error
    with pytest.raises(error, match=r"^limit must be"):
        await repository_class(url).execute_query(BASE, limit=limit)

    assert database.connections == 0


class _Connection:
    def __init__(self, database: FakePostgres) -> None:
        self.connection = database.connect()

    def cursor(self, **kwargs: object) -> object:
        return self.connection.cursor(**kwargs)


def test_a_cap_above_the_largest_fetch_is_read_in_batches(database: FakePostgres) -> None:
    # PostgreSQL reads the count of FETCH FORWARD as a 32-bit integer
    rows, columns, truncated = read_rows(_Connection(database), BASE, 2000, server_side=True, max_fetch=1000)

    assert database.fetches == [1000, 1000, 1]
    assert (len(rows), columns, truncated) == (2000, ["g"], True)


def test_the_batches_stop_at_the_end_of_the_result(database: FakePostgres) -> None:
    rows, _, truncated = read_rows(_Connection(database), BASE, 5000, server_side=True, max_fetch=1000)

    assert database.fetches == [1000, 1000, 1000]
    assert (len(rows), truncated) == (2500, False)


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository_class", "url"), REPOSITORIES)
@pytest.mark.parametrize(
    ("sql", "executed_sql"),
    [(BASE, f"{BASE} LIMIT 1001"), (f"{BASE} LIMIT 5", f"{BASE} LIMIT 5")],
    ids=["appended", "as-written"],
)
async def test_the_error_of_a_query_carries_the_sql_that_ran(
    monkeypatch: pytest.MonkeyPatch, repository_class: type, url: str, sql: str, executed_sql: str
) -> None:
    # A database error can quote the LIMIT added to the SQL: the caller gets that SQL with it
    def fail(*args: object, **kwargs: object) -> None:
        raise psycopg2.ProgrammingError('syntax error at or near "LIMIT"')

    monkeypatch.setattr(f"{repository_class.__module__}.read_rows", fail)
    monkeypatch.setattr(psycopg2, "connect", FakePostgres(rows=ROWS).connect)

    with pytest.raises(SchemaException, match=r'^Query execution failed: syntax error at or near "LIMIT"$') as raised:
        await _repository(repository_class, url).execute_query(sql, limit=1000)

    assert raised.value.details == {"executed_sql": executed_sql}


@pytest.mark.asyncio
@pytest.mark.parametrize(("repository_class", "url"), REPOSITORIES)
async def test_the_text_is_checked_as_the_encoding_of_the_connection_sends_it(
    database: FakePostgres, repository_class: type, url: str, caplog: pytest.LogCaptureFixture
) -> None:
    # EUC_JP sends a yen sign as another character
    sql = "SELECT g, '5\u00a5' AS price FROM events"
    await _repository(repository_class, url).execute_query(sql)
    sent = list(database.statements)

    database.encoding = "EUCJP"
    with pytest.raises(SecurityException, match="ambiguous"):
        await _repository(repository_class, url).execute_query(sql)
    # Logged like every other refusal
    assert [record.getMessage().split(" reason=")[0] for record in caplog.records] == [
        f"Unsafe query rejected sql={sql} LIMIT 1001"
    ]

    assert sent[-1] == f"{sql} LIMIT 1001"
    assert database.statements == sent
