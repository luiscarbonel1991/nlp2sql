"""The LIMIT nlp2sql appends never changes what a valid query returns (#160).

Each query below gets ``LIMIT limit + 1`` from execute_query(): its outer query has no
limit, while a LIMIT, a parenthesis or a keyword-like word sits somewhere else in it.
Each one runs on PostgreSQL, MySQL and MariaDB with the LIMIT (limit=1000) and as
written (limit=None), and must return the same rows. None of them needs a table.
"""

import pytest

from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.core.entities import DatabaseType
from nlp2sql.core.sql_safety import can_append_limit, is_safe_query

pytestmark = pytest.mark.integration

POSTGRES_QUERIES = [
    "SELECT g FROM generate_series(1,5) g /* LIMIT 5 */",
    "SELECT g FROM generate_series(1,5) g -- LIMIT 5",
    "SELECT g FROM generate_series(1,5) g\n-- trailing comment with ) and (",
    "SELECT 'LIMIT 5' AS a",
    "SELECT $$x LIMIT 5$$ AS a",
    "SELECT $q$ ) LIMIT ( $q$ AS a",
    "SELECT E'it''s' AS a",
    "SELECT U&'d\\0061ta' AS a",
    'SELECT "limit" FROM (SELECT 1 AS "limit") s',
    'SELECT s.offset FROM (SELECT 1 AS "offset") s',
    "SELECT procedure FROM (SELECT 1 AS procedure) s",
    "SELECT (SELECT g FROM generate_series(1,5) g LIMIT 1) AS a",
    "SELECT (SELECT g FROM generate_series(1,5) g ORDER BY g DESC LIMIT 1)",
    "SELECT * FROM (SELECT 1 AS a LIMIT 1)",
    "SELECT ARRAY(SELECT 1 LIMIT 1)",
    "SELECT g FROM generate_series(1,5) g WHERE g IN (SELECT 1 LIMIT 1) ORDER BY (g)",
    "WITH x AS MATERIALIZED (SELECT 1 AS a LIMIT 1) SELECT a FROM x",
    "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM r WHERE n < 5) SELECT n FROM r",
    "WITH x AS (SELECT 1 AS a) (SELECT a FROM x) UNION (SELECT a FROM x)",
    "WITH x AS (SELECT 1 AS a) (SELECT a FROM x LIMIT 5) UNION SELECT 2",
    "WITH x AS (SELECT 1 AS a) VALUES (1), (2)",
    "SELECT 1 AS a UNION (SELECT 2 LIMIT 1)",
    "SELECT 1 AS a UNION (SELECT 2 LIMIT 1) ORDER BY 1",
    "SELECT 1 AS a UNION ALL SELECT 2 ORDER BY 1",
    "SELECT 1 AS a INTERSECT SELECT 1",
    "SELECT 1 AS a EXCEPT (SELECT 2)",
    "SELECT g, row_number() OVER (ORDER BY g) FROM generate_series(1,5) g",
    "SELECT g, sum(g) OVER w FROM generate_series(1,5) g WINDOW w AS (ORDER BY g ROWS 1 PRECEDING)",
    "SELECT count(*) FILTER (WHERE g > 2) FROM generate_series(1,5) g",
    "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY g) FROM generate_series(1,5) g",
    "SELECT a, b FROM (VALUES (1,2)) AS v(a, b) GROUP BY GROUPING SETS ((a), (b))",
    "SELECT * FROM unnest(ARRAY[1,2]) WITH ORDINALITY AS u(a, n)",
    "SELECT n.nspname FROM pg_namespace n TABLESAMPLE SYSTEM (100)",
    "SELECT DISTINCT ON (g % 2) g FROM generate_series(1,5) g ORDER BY g % 2, g",
    "SELECT g FROM generate_series(1,5) g WHERE (g, g) IN ((1, 1))",
    "SELECT 1 AS a WHERE 1 = ANY (ARRAY[1, 2])",
    "SELECT 1 AS a WHERE 1 = 1 AND (2 = 2)",
    "SELECT EXISTS (SELECT 1)",
    "SELECT substring('abc' from 1 for 2)",
    "SELECT 1::int AS a",
    "SELECT (1)",
    "SELECT 1 AS a ORDER BY (SELECT 1)",
    "SELECT 1 AS a; -- done",
    "SELECT 1 AS a;; /* x */ ;",
]

MYSQL_QUERIES = [
    "SELECT `limit` FROM (SELECT 1 AS `limit`) s",
    "SELECT s.offset FROM (SELECT 1 AS `offset`) s",
    "SELECT 'x' AS a # LIMIT 5",
    "SELECT 'x' AS a -- LIMIT 5",
    'SELECT "x" AS a',
    "SELECT (SELECT 1 LIMIT 1) AS a",
    "WITH x AS (SELECT 1 AS a LIMIT 1) SELECT a FROM x",
    "SELECT 1 AS a UNION SELECT 2",
    "SELECT 1 AS a UNION (SELECT 2 LIMIT 1)",
    "SELECT 1 AS a UNION (SELECT 2 LIMIT 1) ORDER BY 1",
    "WITH x AS (SELECT 1 AS a) (SELECT a FROM x LIMIT 5) UNION SELECT 2",
    "SELECT 1 AS a INTERSECT SELECT 1",
    "SELECT a, COUNT(*) FROM (SELECT 1 AS a) s GROUP BY a WITH ROLLUP",
    "SELECT a FROM (SELECT 1 AS a) s WINDOW w AS (ORDER BY a)",
    "SELECT GROUP_CONCAT(a ORDER BY a SEPARATOR ',') FROM (SELECT 1 AS a) s",
    "SELECT 1 AS a FROM DUAL WHERE 1 IN (1)",
    "SELECT 1 AS a ORDER BY (a)",
    "SELECT 1 AS a; # done",
]

# MariaDB's GROUP_CONCAT takes a LIMIT of its own; MySQL's does not
MARIADB_QUERIES = ["SELECT GROUP_CONCAT(a ORDER BY a LIMIT 1) FROM (SELECT 1 AS a UNION SELECT 2) s"]

# Queries that keep their SQL: the body is one query in parentheses with a limit of its own,
# then an ORDER BY. PostgreSQL puts a LIMIT appended after it into that query, where it
# was "multiple LIMIT clauses not allowed" (or OFFSET).
KEPT_QUERIES = [
    "WITH x AS (SELECT 1 AS a UNION ALL SELECT 2) (SELECT a FROM x LIMIT 5) ORDER BY a",
    "WITH x AS (SELECT 1 AS a UNION ALL SELECT 2) ((SELECT a FROM x LIMIT 5)) ORDER BY a",
]
POSTGRES_KEPT_QUERIES = ["WITH x AS (SELECT 1 AS a UNION ALL SELECT 2) (SELECT a FROM x OFFSET 1) ORDER BY a"]


def _same_rows(rows: list[dict]) -> list[str]:
    """The rows in an order of their own: a LIMIT that keeps every row may change the plan."""
    return sorted(repr(sorted(row.items())) for row in rows)


async def _with_and_without_the_limit(repository: object, sql: str) -> None:
    capped = await repository.execute_query(sql, limit=1000)
    as_written = await repository.execute_query(sql, limit=None)

    assert capped["executed_sql"].endswith(" LIMIT 1001")
    assert as_written["executed_sql"] == sql
    assert capped["columns"] == as_written["columns"]
    assert _same_rows(capped["results"]) == _same_rows(as_written["results"])
    assert capped["truncated"] is as_written["truncated"] is False


async def _kept_as_written(repository: object, sql: str) -> None:
    capped = await repository.execute_query(sql, limit=1000)
    as_written = await repository.execute_query(sql, limit=None)

    assert capped["executed_sql"] == sql
    assert capped["results"] == as_written["results"]
    assert capped["truncated"] is False


@pytest.mark.parametrize(
    ("queries", "dialect"),
    [(POSTGRES_QUERIES, None), (MYSQL_QUERIES + MARIADB_QUERIES, DatabaseType.MYSQL)],
    ids=["postgres", "mysql"],
)
def test_every_query_here_gets_the_limit(queries: list[str], dialect: object) -> None:
    for sql in queries:
        assert is_safe_query(sql, dialect=dialect) == (True, ""), sql
        assert can_append_limit(sql, dialect=dialect), sql


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", POSTGRES_QUERIES)
async def test_postgres_returns_the_same_rows(sql: str, postgres_available: str) -> None:
    await _with_and_without_the_limit(PostgreSQLRepository(postgres_available), sql)


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", MYSQL_QUERIES + MARIADB_QUERIES)
async def test_mysql_and_mariadb_return_the_same_rows(sql: str, mysql_available: str) -> None:
    pytest.importorskip("pymysql")
    from nlp2sql.adapters.mysql_repository import MySQLRepository

    if sql in MARIADB_QUERIES and not mysql_available.startswith("mariadb://"):
        pytest.skip("MySQL's GROUP_CONCAT takes no LIMIT")
    await _with_and_without_the_limit(MySQLRepository(mysql_available), sql)


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", KEPT_QUERIES + POSTGRES_KEPT_QUERIES)
async def test_postgres_runs_a_parenthesized_body_as_written(sql: str, postgres_available: str) -> None:
    await _kept_as_written(PostgreSQLRepository(postgres_available), sql)


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", KEPT_QUERIES)
async def test_mysql_and_mariadb_run_a_parenthesized_body_as_written(sql: str, mysql_available: str) -> None:
    pytest.importorskip("pymysql")
    from nlp2sql.adapters.mysql_repository import MySQLRepository

    await _kept_as_written(MySQLRepository(mysql_available), sql)
