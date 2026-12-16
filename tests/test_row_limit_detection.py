"""When nlp2sql may append LIMIT cap + 1 to a query: only when its outer query has no limit (#160).

Before, apply_row_limit appended no LIMIT when the word LIMIT was anywhere in the code, as
in a CTE or a subquery, and appended one after FETCH FIRST, OFFSET, EXPLAIN, row locks and
SELECT TOP, which made a syntax error or explained another plan. It also lowered any limit
to 1000. tests/test_row_limit_detection_against_servers.py runs every query below that
gets the LIMIT on PostgreSQL, MySQL and MariaDB, with and without it.
"""

import pytest

from nlp2sql.core.entities import DatabaseType
from nlp2sql.core.sql_safety import apply_row_limit, can_append_limit, has_limit_word, is_explain, literal_outer_limit

POSTGRES_RULES = None
MYSQL_RULES = DatabaseType.MYSQL

# Queries that get the LIMIT under the rules of every server
APPENDED_EVERYWHERE = {
    "plain": "SELECT * FROM t",
    "limit-in-a-cte": "WITH x AS (SELECT * FROM t LIMIT 5) SELECT * FROM x",
    "limit-in-a-derived-table": "SELECT * FROM (SELECT * FROM t LIMIT 5) s",
    "limit-in-an-in-subquery": "SELECT * FROM t WHERE id IN (SELECT id FROM u LIMIT 5)",
    "union": "SELECT a FROM t UNION SELECT b FROM u",
    "union-all": "SELECT a FROM t UNION ALL SELECT b FROM u",
    "intersect": "SELECT a FROM t INTERSECT SELECT b FROM u",
    "except": "SELECT a FROM t EXCEPT SELECT b FROM u",
    "union-with-a-parenthesized-last-branch": "SELECT a FROM t UNION (SELECT b FROM u LIMIT 5)",
    # A set operation of parenthesized queries is a query of its own, which takes a LIMIT
    "cte-then-parenthesized-union-branch": "WITH x AS (SELECT 1 AS a) (SELECT a FROM x LIMIT 5) UNION SELECT 2",
    "trailing-semicolon": "SELECT * FROM t;",
    "trailing-dash-comment": "SELECT * FROM t -- note",
    "semicolon-then-comment": "SELECT * FROM t; -- done",
    "limit-in-a-block-comment": "SELECT * FROM t /* LIMIT 5 */",
    "window-clause": "SELECT a, count(*) FROM t GROUP BY a WINDOW w AS (PARTITION BY a)",
    "qualified-offset": "SELECT t.offset FROM t",
    "ends-in-a-scalar-subquery": "SELECT (SELECT max(g) FROM t LIMIT 1)",
    "limit-in-a-literal": "SELECT 'LIMIT 5' AS a FROM t",
    "where-in-parentheses": "SELECT a FROM t WHERE (a > 1)",
    "substring-for": "SELECT substring(a FROM 1 FOR 2) FROM t",
}

# Queries that get the LIMIT under PostgreSQL's rules (dollar quotes, E'' and U&'' strings)
APPENDED_UNDER_POSTGRES_RULES = {
    "dollar-quoted-parentheses": "SELECT $q$ ) LIMIT ( $q$ AS a",
    "escape-string": "SELECT E'it''s' AS a",
    "unicode-string": "SELECT U&'d\\0061ta' AS a",
    "grouping-sets": "SELECT a, b FROM t GROUP BY GROUPING SETS ((a), (b))",
    "tablesample": "SELECT * FROM t TABLESAMPLE SYSTEM (100)",
    "with-ordinality": "SELECT * FROM unnest(ARRAY[1, 2]) WITH ORDINALITY AS u(a, n)",
    "within-group": "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY g) FROM t",
    "filter": "SELECT count(*) FILTER (WHERE g > 2) FROM t",
    "any-array": "SELECT a FROM t WHERE a = ANY (ARRAY[1, 2])",
    "cte-then-values": "WITH x AS (SELECT 1 AS a) VALUES (1), (2)",
    # Only MySQL and MariaDB reserve the word
    "column-named-procedure": "SELECT procedure FROM visits",
}

# Queries that get the LIMIT under MySQL's rules (backticks, # comments)
APPENDED_UNDER_MYSQL_RULES = {
    "limit-inside-group-concat": "SELECT GROUP_CONCAT(a ORDER BY a LIMIT 3) FROM t",
    "with-rollup": "SELECT a, COUNT(*) FROM t GROUP BY a WITH ROLLUP",
    "backtick-limit": "SELECT `limit` FROM t",
    "hash-comment": "SELECT 'x' AS a # LIMIT 5",
    "semicolon-then-hash-comment": "SELECT 1; # done",
    "parenthesized-union": "(SELECT 1) UNION (SELECT 2)",
}

# Queries that keep their SQL under the rules of every server
KEPT_EVERYWHERE = {
    "limit": "SELECT * FROM t LIMIT 10",
    "larger-limit": "SELECT * FROM t LIMIT 3000000",
    "limit-all": "SELECT * FROM t LIMIT ALL",
    "offset-only": "SELECT * FROM t OFFSET 5",
    "fetch-first": "SELECT * FROM t ORDER BY a FETCH FIRST 5 ROWS ONLY",
    "fetch-next": "SELECT * FROM t ORDER BY a FETCH NEXT 1 ROW ONLY",
    "offset-fetch-with-ties": "SELECT * FROM t ORDER BY a OFFSET 1 ROWS FETCH NEXT 2 ROWS WITH TIES",
    "union-with-a-limit": "SELECT a FROM t UNION SELECT b FROM u LIMIT 10",
    "parenthesized-body": "(SELECT a FROM t LIMIT 5)",
    "cte-then-parenthesized-body": "WITH x AS (SELECT 1 AS a) (SELECT a FROM x LIMIT 5)",
    # PostgreSQL puts a LIMIT after the ORDER BY into the query in the parentheses
    "parenthesized-body-then-order-by": "(SELECT a FROM t LIMIT 5) ORDER BY a",
    "cte-then-parenthesized-body-then-order-by": "WITH x AS (SELECT 1 AS a) (SELECT a FROM x LIMIT 5) ORDER BY a",
    "cte-then-doubly-parenthesized-body": "WITH x AS (SELECT 1 AS a) ((SELECT a FROM x OFFSET 1)) ORDER BY a",
    "cte-then-parenthesized-union-then-order-by": (
        "WITH x AS (SELECT 1 AS a) ((SELECT a FROM x) UNION (SELECT 2) LIMIT 5) ORDER BY 1"
    ),
    "explain": "EXPLAIN SELECT * FROM t",
    "explain-analyze": "explain analyze select 1",
    "for-share": "SELECT * FROM t FOR SHARE",
    "for-update": "SELECT * FROM t FOR UPDATE",
    "for-system-time": "SELECT * FROM t FOR SYSTEM_TIME AS OF TIMESTAMP '2024-01-01 00:00:00'",
    "lock-in-share-mode": "SELECT * FROM t LOCK IN SHARE MODE",
    "select-top": "SELECT TOP 10 * FROM t",
    "select-distinct-top": "SELECT DISTINCT TOP 5 a FROM t",
    "unterminated-literal": "SELECT 'it''s",
    "unbalanced-open": "SELECT (a FROM t",
    "unbalanced-close": "SELECT a) FROM t",
    "empty": "",
    "only-a-comment": "-- nothing here",
    "limit-after-a-comment": "SELECT * FROM t /* first */ LIMIT 5 -- five",
}

# Queries that keep their SQL under MySQL's rules only
KEPT_UNDER_MYSQL_RULES = {
    "limit-offset-count": "SELECT * FROM t LIMIT 2, 1500",
    "procedure-analyse": "SELECT a FROM t PROCEDURE ANALYSE()",
    "column-named-procedure": "SELECT procedure FROM visits",
    "column-named-offset": "SELECT offset FROM t",
}


def _cases(*groups: dict[str, str]) -> list:
    return [pytest.param(sql, id=name) for group in groups for name, sql in group.items()]


@pytest.mark.parametrize("sql", _cases(APPENDED_EVERYWHERE, APPENDED_UNDER_POSTGRES_RULES))
def test_appends_under_postgres_rules(sql: str) -> None:
    assert can_append_limit(sql, dialect=POSTGRES_RULES) is True
    assert can_append_limit(sql, dialect=DatabaseType.REDSHIFT) is True


@pytest.mark.parametrize("sql", _cases(APPENDED_EVERYWHERE, APPENDED_UNDER_MYSQL_RULES))
def test_appends_under_mysql_rules(sql: str) -> None:
    assert can_append_limit(sql, dialect=MYSQL_RULES) is True


@pytest.mark.parametrize("sql", _cases(KEPT_EVERYWHERE))
@pytest.mark.parametrize("dialect", [POSTGRES_RULES, MYSQL_RULES], ids=["postgres", "mysql"])
def test_keeps_the_sql_with_an_outer_limit_or_in_doubt(sql: str, dialect: object) -> None:
    assert can_append_limit(sql, dialect=dialect) is False
    assert apply_row_limit(sql, 1001, dialect=dialect) == sql


@pytest.mark.parametrize("sql", _cases(KEPT_UNDER_MYSQL_RULES))
def test_keeps_the_sql_under_mysql_rules(sql: str) -> None:
    assert can_append_limit(sql, dialect=MYSQL_RULES) is False
    assert apply_row_limit(sql, 1001, dialect=MYSQL_RULES) == sql


def test_a_limit_only_in_a_cte_or_subquery_does_not_stop_the_append() -> None:
    cte = "WITH x AS (SELECT * FROM t LIMIT 5) SELECT * FROM x"
    subquery = "SELECT * FROM t WHERE id IN (SELECT id FROM u LIMIT 5)"

    assert apply_row_limit(cte, 1001) == f"{cte} LIMIT 1001"
    assert apply_row_limit(subquery, 1001) == f"{subquery} LIMIT 1001"
    assert apply_row_limit(cte, 1001, dialect=MYSQL_RULES) == f"{cte} LIMIT 1001"


def test_fetch_first_is_a_limit() -> None:
    # A LIMIT after it was a syntax error on PostgreSQL
    sql = "SELECT a FROM t ORDER BY a FETCH FIRST 5 ROWS ONLY"

    assert apply_row_limit(sql, 1001) == sql


def test_offset_is_a_limit() -> None:
    # MySQL has no OFFSET without LIMIT: in doubt, nothing is appended
    sql = "SELECT * FROM t OFFSET 5"

    assert apply_row_limit(sql, 1001) == sql


@pytest.mark.parametrize("sql", ["EXPLAIN SELECT * FROM t", "-- plan\nEXPLAIN ANALYZE SELECT * FROM t"])
def test_explain_is_never_limited(sql: str) -> None:
    # A LIMIT explained another plan than the one of the query
    assert apply_row_limit(sql, 1001) == sql


def test_the_limit_is_not_lowered() -> None:
    assert apply_row_limit("SELECT * FROM t", 5000) == "SELECT * FROM t LIMIT 5000"
    assert apply_row_limit("SELECT * FROM t", 2**63 - 1) == "SELECT * FROM t LIMIT 9223372036854775807"


@pytest.mark.parametrize("sql", ["SELECT 'x", "SELECT 1 /* open", 'SELECT U&"d\\0061ta"'])
def test_unreadable_sql_is_left_alone(sql: str) -> None:
    # is_safe_query refuses these before any repository appends a LIMIT
    assert apply_row_limit(sql, 100) == sql


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("SELECT * FROM t FOR SHARE", POSTGRES_RULES),
        ("SELECT * FROM t LOCK IN SHARE MODE", MYSQL_RULES),
        ("SELECT * FROM t FOR SYSTEM_TIME AS OF TIMESTAMP '2024-01-01 00:00:00'", MYSQL_RULES),
        ("SELECT TOP 10 * FROM t", DatabaseType.REDSHIFT),
        ("SELECT a FROM t PROCEDURE ANALYSE()", MYSQL_RULES),
    ],
    ids=["for-share", "lock-in-share-mode", "for-system-time", "select-top", "procedure-analyse"],
)
def test_locks_top_and_procedure_are_left_alone(sql: str, dialect: object) -> None:
    # MySQL and MariaDB refuse a LIMIT after a lock clause or PROCEDURE, and Redshift with
    # TOP. MariaDB takes one after FOR SYSTEM_TIME, but FOR is not told apart: in doubt
    assert apply_row_limit(sql, 1001, dialect=dialect) == sql


@pytest.mark.parametrize("comment", ["# note", "-- note"], ids=["hash", "dashes"])
def test_code_after_a_lone_carriage_return_in_a_comment_is_doubt_under_mysql_rules(comment: str) -> None:
    # MySQL and MariaDB end a # or -- comment at a line feed only: there the code after the
    # carriage return, and a LIMIT appended to it, are part of the comment
    sql = f"SELECT a FROM t {comment}\r WHERE a > 1"  # noqa: S608 - fixed SQL

    assert apply_row_limit(sql, 1001, dialect=MYSQL_RULES) == sql
    # A line feed ends the comment on every server
    assert apply_row_limit(sql.replace("\r", "\r\n"), 1001, dialect=MYSQL_RULES).endswith("WHERE a > 1 LIMIT 1001")
    at_the_end = f"SELECT a FROM t\r{comment}\r"  # noqa: S608 - fixed SQL
    assert apply_row_limit(at_the_end, 1001, dialect=MYSQL_RULES) == "SELECT a FROM t LIMIT 1001"


def test_postgresql_ends_a_comment_at_a_carriage_return() -> None:
    sql = "SELECT a FROM t -- note\r WHERE a > 1"

    assert apply_row_limit(sql, 1001) == f"{sql} LIMIT 1001"


@pytest.mark.parametrize("limit", [2.5, True], ids=["float", "bool"])
def test_a_limit_that_is_not_a_whole_number_is_refused(limit: object) -> None:
    with pytest.raises(TypeError, match="limit must be a whole number"):
        apply_row_limit("SELECT * FROM t", limit)


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("WITH x AS (SELECT 1 LIMIT 5) SELECT * FROM x", POSTGRES_RULES),
        ("SELECT a FROM t ORDER BY a FETCH FIRST 5 ROWS ONLY", POSTGRES_RULES),
        ("SELECT * FROM t OFFSET 5", POSTGRES_RULES),
        ("SELECT * FROM t limit 5", MYSQL_RULES),
    ],
    ids=["limit-in-a-cte", "fetch-first", "offset", "lowercase-limit-mysql"],
)
def test_has_limit_word(sql: str, dialect: object) -> None:
    assert has_limit_word(sql, dialect=dialect) is True


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        ("SELECT 'LIMIT' FROM t", POSTGRES_RULES),
        ("SELECT t.limit FROM t", POSTGRES_RULES),
        ('SELECT "limit" FROM t', POSTGRES_RULES),
        ("SELECT * FROM t -- LIMIT 5", POSTGRES_RULES),
        ("SELECT 'x", POSTGRES_RULES),
        ("SELECT `limit` FROM t # LIMIT 5", MYSQL_RULES),
    ],
    ids=["literal", "qualified-name", "quoted-name", "comment", "unreadable", "backticks-and-hash-comment-mysql"],
)
def test_has_no_limit_word(sql: str, dialect: object) -> None:
    assert has_limit_word(sql, dialect=dialect) is False


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("EXPLAIN SELECT 1", True),
        ("explain analyze select 1", True),
        ("/* plan */ EXPLAIN SELECT 1", True),
        ("SELECT 'EXPLAIN'", False),
        ("WITH x AS (SELECT 1) SELECT * FROM x", False),
        ("EXPLAIN SELECT 'x", False),
        ("", False),
    ],
    ids=["explain", "lowercase", "after-a-comment", "literal", "with", "unreadable", "empty"],
)
def test_is_explain(sql: str, expected: bool) -> None:
    assert is_explain(sql) is expected


# The row count of the outer query's own limit, when it is a whole number written in digits.
# The PostgreSQL repository reads SQL whose count is at most the cap on a client cursor
# (parallel plans allowed): that LIMIT bounds the result.
LITERAL_LIMITS = {
    "limit": ("SELECT * FROM t LIMIT 10", 10),
    "limit-zero": ("SELECT * FROM t LIMIT 0", 0),
    "leading-zeros": ("SELECT * FROM t LIMIT 007", 7),
    "limit-offset": ("SELECT * FROM t ORDER BY a LIMIT 10 OFFSET 5", 10),
    "offset-limit": ("SELECT * FROM t ORDER BY a OFFSET 5 LIMIT 10", 10),
    "limit-large-offset": ("SELECT * FROM t ORDER BY a LIMIT 3 OFFSET 3000000", 3),
    "limit-offset-rows": ("SELECT * FROM t ORDER BY a LIMIT 10 OFFSET 5 ROWS", 10),
    "offset-rows-limit": ("SELECT * FROM t ORDER BY a OFFSET 5 ROWS LIMIT 10", 10),
    # The offset does not change how many rows come back, whatever it is
    "limit-offset-parameter": ("SELECT * FROM t ORDER BY a LIMIT 10 OFFSET $1", 10),
    "offset-subquery-limit": ("SELECT * FROM t ORDER BY a OFFSET (SELECT count(*) FROM u) LIMIT 10", 10),
    "fetch-first": ("SELECT * FROM t ORDER BY a FETCH FIRST 5 ROWS ONLY", 5),
    "fetch-next-row": ("SELECT * FROM t ORDER BY a FETCH NEXT 1 ROW ONLY", 1),
    "offset-rows-fetch-first": ("SELECT * FROM t ORDER BY a OFFSET 1 ROWS FETCH FIRST 5 ROWS ONLY", 5),
    "offset-row-fetch-next": ("SELECT * FROM t ORDER BY a OFFSET 1 ROW FETCH NEXT 2 ROWS ONLY", 2),
    "offset-fetch-first": ("SELECT * FROM t ORDER BY a OFFSET 1 FETCH FIRST 5 ROWS ONLY", 5),
    "fetch-first-then-offset": ("SELECT * FROM t ORDER BY a FETCH FIRST 5 ROWS ONLY OFFSET 2", 5),
    "fetch-first-row-without-a-number": ("SELECT * FROM t ORDER BY a FETCH FIRST ROW ONLY", 1),
    "fetch-next-rows-without-a-number": ("SELECT * FROM t ORDER BY a FETCH NEXT ROWS ONLY", 1),
    "lowercase": ("select * from t order by a limit 7 offset 1", 7),
    "mixed-case": ("SeLeCt * FrOm t OrDeR bY a LiMiT 7 oFfSeT 1", 7),
    "mixed-case-fetch": ("select * from t order by a Offset 1 Rows Fetch First 3 Rows Only", 3),
    "comments-between-tokens": ("SELECT * FROM t LIMIT /* top */ 10 -- ten\n OFFSET /* skip */ 2", 10),
    "comments-between-fetch-words": ("SELECT * FROM t FETCH /* a */ FIRST -- b\n 4 /* c */ ROWS ONLY", 4),
    "line-breaks": ("SELECT *\nFROM t\nLIMIT\n10\n", 10),
    # PostgreSQL ends a -- comment at a carriage return
    "after-a-comment-ended-by-a-carriage-return": ("SELECT a FROM t -- note\r LIMIT 5", 5),
    "trailing-semicolon": ("SELECT * FROM t LIMIT 10;", 10),
    "trailing-semicolon-and-comment": ("SELECT * FROM t LIMIT 10; -- done", 10),
    "limit-of-a-union": ("SELECT a FROM t UNION SELECT b FROM u LIMIT 10", 10),
    "limit-after-a-cte-with-its-own": ("WITH x AS (SELECT * FROM t LIMIT 5000) SELECT * FROM x LIMIT 10", 10),
    "limit-after-a-subquery-with-its-own": ("SELECT * FROM (SELECT * FROM t LIMIT 5000) s LIMIT 10", 10),
    "limit-after-a-parenthesized-body": ("(SELECT a FROM t) LIMIT 5", 5),
    "quoted-limit-column": ('SELECT "limit" FROM t LIMIT 3', 3),
}

NO_LITERAL_LIMIT = {
    "no-limit": "SELECT * FROM t",
    "limit-all": "SELECT * FROM t LIMIT ALL",
    "limit-null": "SELECT * FROM t LIMIT NULL",
    "dollar-parameter": "SELECT * FROM t LIMIT $1",
    "format-parameter": "SELECT * FROM t LIMIT %s",
    "named-format-parameter": "SELECT * FROM t LIMIT %(n)s",
    "colon-parameter": "SELECT * FROM t LIMIT :n",
    "question-mark-parameter": "SELECT * FROM t LIMIT ?",
    "expression": "SELECT * FROM t LIMIT 10+1",
    "expression-with-spaces": "SELECT * FROM t LIMIT 10 + 1",
    "negative": "SELECT * FROM t LIMIT -1",
    "plus-sign": "SELECT * FROM t LIMIT +5",
    "parenthesized-value": "SELECT * FROM t LIMIT (10)",
    "subquery": "SELECT * FROM t LIMIT (SELECT 10)",
    "cast-operator": "SELECT * FROM t LIMIT 10::bigint",
    "cast-function": "SELECT * FROM t LIMIT CAST(10 AS bigint)",
    "function-call": "SELECT * FROM t LIMIT greatest(1, 2)",
    "string": "SELECT * FROM t LIMIT '10'",
    "decimal": "SELECT * FROM t LIMIT 10.5",
    "decimal-zero": "SELECT * FROM t LIMIT 10.0",
    "trailing-point": "SELECT * FROM t LIMIT 10.",
    "exponent": "SELECT * FROM t LIMIT 1e3",
    "hexadecimal": "SELECT * FROM t LIMIT 0x10",
    "underscores": "SELECT * FROM t LIMIT 1_000",
    "column": "SELECT * FROM t LIMIT n",
    "limit-without-a-count": "SELECT * FROM t LIMIT",
    "mysql-offset-count": "SELECT * FROM t LIMIT 2, 1500",
    "fetch-with-ties": "SELECT * FROM t ORDER BY a FETCH FIRST 5 ROWS WITH TIES",
    "offset-fetch-with-ties": "SELECT * FROM t ORDER BY a OFFSET 1 ROWS FETCH NEXT 2 ROWS WITH TIES",
    "fetch-row-with-ties": "SELECT * FROM t ORDER BY a FETCH FIRST ROW WITH TIES",
    "fetch-percent": "SELECT * FROM t ORDER BY a FETCH FIRST 10 PERCENT ROWS ONLY",
    "fetch-parameter": "SELECT * FROM t ORDER BY a FETCH FIRST $1 ROWS ONLY",
    "fetch-parenthesized": "SELECT * FROM t ORDER BY a FETCH FIRST (5) ROWS ONLY",
    "fetch-expression": "SELECT * FROM t ORDER BY a FETCH FIRST 2 + 3 ROWS ONLY",
    "fetch-decimal": "SELECT * FROM t ORDER BY a FETCH FIRST 5.0 ROWS ONLY",
    "fetch-without-only": "SELECT * FROM t ORDER BY a FETCH FIRST 5 ROWS",
    "fetch-without-first": "SELECT * FROM t ORDER BY a FETCH 5 ROWS ONLY",
    "offset-only": "SELECT * FROM t OFFSET 5",
    "offset-rows-only": "SELECT * FROM t ORDER BY a OFFSET 5 ROWS",
    "offset-without-a-value": "SELECT * FROM t OFFSET LIMIT 5",
    "two-limits": "SELECT * FROM t LIMIT 5 LIMIT 6",
    "limit-and-fetch": "SELECT * FROM t LIMIT 5 FETCH FIRST 3 ROWS ONLY",
    "two-offsets": "SELECT * FROM t LIMIT 5 OFFSET 1 OFFSET 2",
    "limit-then-a-row-lock": "SELECT * FROM t LIMIT 5 FOR UPDATE",
    "offset-then-a-row-lock": "SELECT * FROM t LIMIT 5 OFFSET 1 FOR SHARE",
    "offset-then-lock-in-share-mode": "SELECT * FROM t LIMIT 5 OFFSET 1 LOCK IN SHARE MODE",
    "limit-then-a-second-statement": "SELECT 1 LIMIT 1; SELECT * FROM t",
    "offset-then-a-second-statement": "SELECT 1 OFFSET 0; SELECT * FROM t LIMIT 5",
    # The LIMIT bounds the last statement only: a client cursor would receive every row of the first
    "limit-of-the-second-statement": "SELECT * FROM t; SELECT * FROM u LIMIT 5",
    # More digits than int() reads (4300 by default): it raised ValueError
    "more-digits-than-int-reads": f"SELECT * FROM t LIMIT 1{'0' * 5000}",  # noqa: S608 - fixed SQL
    "limit-in-a-cte": "WITH x AS (SELECT * FROM t LIMIT 5) SELECT * FROM x",
    "limit-in-a-subquery": "SELECT * FROM (SELECT * FROM t LIMIT 5) s",
    "limit-in-an-in-subquery": "SELECT * FROM t WHERE id IN (SELECT id FROM u LIMIT 5)",
    "limit-in-a-scalar-subquery": "SELECT (SELECT max(g) FROM t LIMIT 1)",
    "parenthesized-body": "(SELECT a FROM t LIMIT 5)",
    "parenthesized-body-then-order-by": "(SELECT a FROM t LIMIT 5) ORDER BY a",
    "cte-then-parenthesized-body": "WITH x AS (SELECT 1 AS a) (SELECT a FROM x LIMIT 5)",
    "union-with-a-parenthesized-last-branch": "SELECT a FROM t UNION (SELECT b FROM u LIMIT 5)",
    "limit-in-a-block-comment": "SELECT * FROM t /* LIMIT 5 */",
    "limit-in-a-line-comment": "SELECT * FROM t -- LIMIT 5",
    "limit-in-a-literal": "SELECT 'LIMIT 5' AS a FROM t",
    "qualified-limit-column": "SELECT t.limit FROM t",
    "select-top": "SELECT TOP 10 * FROM t",
    "explain": "EXPLAIN SELECT * FROM t LIMIT 5",
    "explain-after-a-comment": "/* plan */ explain analyze select * from t limit 5",
    "unbalanced": "SELECT (a FROM t LIMIT 5",
    "unreadable": "SELECT 'x LIMIT 5",
    "empty": "",
    "only-a-comment": "-- LIMIT 5",
}


@pytest.mark.parametrize(
    ("sql", "expected"), [pytest.param(sql, rows, id=name) for name, (sql, rows) in LITERAL_LIMITS.items()]
)
def test_literal_outer_limit_reads_a_whole_number(sql: str, expected: int) -> None:
    assert literal_outer_limit(sql) == expected
    # The SQL keeps its limit: nlp2sql appends none
    assert can_append_limit(sql) is False


@pytest.mark.parametrize("sql", _cases(NO_LITERAL_LIMIT))
def test_literal_outer_limit_is_none_in_doubt(sql: str) -> None:
    assert literal_outer_limit(sql) is None


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT * FROM t LIMIT 10 # ten", 10),
        ("SELECT `limit` FROM t LIMIT 3", 3),
        # MySQL and MariaDB end a # comment at a line feed only: the LIMIT is in the comment
        ("SELECT a FROM t # note\r LIMIT 5", None),
        ("SELECT a FROM t LIMIT 5 OFFSET 1 PROCEDURE ANALYSE()", None),
    ],
    ids=["hash-comment", "backtick-limit-column", "limit-after-a-lone-carriage-return", "offset-then-procedure"],
)
def test_literal_outer_limit_under_mysql_rules(sql: str, expected: int | None) -> None:
    assert literal_outer_limit(sql, dialect=MYSQL_RULES) == expected
