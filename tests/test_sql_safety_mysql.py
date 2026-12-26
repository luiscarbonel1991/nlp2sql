"""The read-only check reads a query the way MySQL and MariaDB do when told the dialect.

The queries of the first test were run on mysql:8.4 and mariadb:11.4: at least one of
the two executes the part that the PostgreSQL reading of the query treats as a
literal or a comment.
"""

import pytest

from nlp2sql.core.entities import DatabaseType
from nlp2sql.core.sql_safety import apply_row_limit, is_safe_query


def check(sql: str) -> tuple[bool, str]:
    return is_safe_query(sql, dialect=DatabaseType.MYSQL)


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        # MariaDB reads $a$ as a name, so what follows is code, not a dollar-quoted string
        ("SELECT 1 AS $a$, sleep(600) AS $a$", "prohibited function sleep()"),
        ("SELECT 1 AS $$, load_file('/etc/passwd') AS $$", "prohibited function load_file()"),
        # 5--1 is 5 - (-1): no comment starts there
        ("SELECT 5--1, sleep(600)", "prohibited function sleep()"),
        ("SELECT 1 --x\n FROM t; DELETE FROM t", "prohibited operation"),
        # The server runs what is inside these comments
        ("SELECT 1 /*! , sleep(600) */", "Comments that the server runs"),
        ("SELECT 1 /*!50000 , sleep(600) */", "Comments that the server runs"),
        ("SELECT 1 /*M! , sleep(600) */", "Comments that the server runs"),
        ("SELECT /*+ SET_VAR(max_execution_time=0) */ * FROM orders", "Comments that the server runs"),
        # A backtick name can hold a quote; the code after it is still code
        ("SELECT `it's`, sleep(600), `it's` FROM t", "prohibited function sleep()"),
        ("SELECT * FROM users INTO OUTFILE '/var/lib/mysql-files/users.csv'", "prohibited operation"),
        ("SELECT body FROM posts INTO DUMPFILE '/tmp/x'", "prohibited operation"),
        ("SELECT NEXT VALUE FOR order_seq", "prohibited operation"),
    ],
)
def test_code_that_mysql_runs_is_not_read_as_a_literal_or_a_comment(sql: str, reason: str) -> None:
    is_safe, error = check(sql)

    assert is_safe is False
    assert reason in error


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT sleep(600)",
        "SELECT sleep (600)",
        "SELECT sleep/**/(600)",
        "SELECT `sleep`(600)",
        'SELECT "sleep"(600)',
        "SELECT benchmark(100000000, md5('x'))",
        "SELECT load_file('/etc/passwd')",
        "SELECT get_lock('orders', 3600)",
        "SELECT release_all_locks()",
        "SELECT nextval(order_seq)",
    ],
)
def test_prohibited_mysql_functions_are_found_however_they_are_written(sql: str) -> None:
    is_safe, error = check(sql)

    assert is_safe is False
    assert "prohibited function" in error


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        (r"SELECT 'a\'' , sleep(600), ''", "ambiguous"),
        (r'SELECT "a\"" , sleep(600), ""', "ambiguous"),
        ("SELECT `abc", "unterminated quoted identifier"),
        ('SELECT "abc', "unterminated string"),
        ("SELECT 1 # note\n; DELETE FROM users", "prohibited operation"),
        # MariaDB reads \\N as NULL wherever it stands, and [a] as a name with sql_mode MSSQL
        ("SELECT 1 + \\N AS total", "not allowed outside a string"),
        ("SELECT 1 AS [total]", "not allowed outside a string"),
        # Whether a comment starts here depends on the character set of the connection
        ("SELECT 5--\u20ac", "must be followed by a space"),
        ("SELECT 5--\u00a0", "must be followed by a space"),
        # MariaDB finds an error in a number like these, MySQL skips it and reads on
        ("SELECT price 1.e FROM t", "exponent without digits"),
        ("SELECT price 1.0E+ FROM t", "exponent without digits"),
        ("SELECT price .5e- FROM t", "exponent without digits"),
        ("SELECT CASE WHEN id = 1 THEN 1.ELSE 2 END FROM t", "exponent without digits"),
        # Not a name: both servers read a number after a quoted name, a space or 0xFF
        ("SELECT `t`.1er_nombre FROM t", "exponent without digits"),
        ("SELECT t .1er_nombre FROM t", "exponent without digits"),
        ("SELECT 0x41.5e FROM t", "exponent without digits"),
        ("SELECT t.5e-0x41.5e FROM t", "exponent without digits"),
        # MySQL reads the names 5e and @t.5e, a minus and the number 1.e
        ("SELECT t.5e-1.e FROM t", "exponent without digits"),
        ("SELECT @t.5e+1.E- 1 FROM t", "exponent without digits"),
        ("SELECT @1e-1.e FROM t", "exponent without digits"),
        # and here the name 5e, a minus and the numbers 1e5 and .1e
        ("SELECT t.5e-1e5.1e FROM t", "exponent without digits"),
        ("SELECT @t.5e-1.e5.1e- 1 FROM t", "exponent without digits"),
    ],
)
def test_queries_the_check_cannot_read_reliably_are_rejected(sql: str, reason: str) -> None:
    is_safe, error = check(sql)

    assert is_safe is False
    assert reason in error


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT `order`, `select`, `into` FROM `audit log`",
        "SELECT `a``b` FROM t",
        'SELECT name FROM users WHERE status = "please DELETE me"',
        'SELECT "say ""hi""" AS greeting',
        "SELECT id FROM users # active only; DELETE later",
        "SELECT id FROM users -- active only; DELETE later",
        "SELECT price - -1, 5--1 FROM products",
        "SELECT CAST(name AS CHAR CHARACTER SET utf8mb4) FROM users",
        "SELECT CONVERT(name USING utf8mb4), _utf8mb4'x', 0x41 FROM users",
        "SELECT price$usd FROM products",
        "SELECT 1.5e3, 1.e5, .5E-1, 1e+2, 1.5, t1.e, price*1. FROM t1",
        r"SELECT name FROM users WHERE name LIKE '%\_%'",
        "SELECT id FROM users LIMIT 5, 10",
        # A name that starts with a digit, right after the dot of an unquoted name
        "SELECT t.1er_nombre, t.2e_adresse, t.3eme, t.1e FROM ventas.2024export t",
        "SELECT 2024_ventas.1er_trimestre, ventas.2024_ventas.2e FROM ventas.2024_ventas",
        "SELECT 2020budget.1er_trimestre, 100x.2e FROM 2020budget, 100x",
        "SELECT 1e-1, 2.5e-3.5, t.5e-1.5, 1e-1.e5, t.5e1.e1, shop.2024.email FROM t",
    ],
)
def test_ordinary_mysql_queries_are_allowed(sql: str) -> None:
    assert check(sql) == (True, "")


@pytest.mark.parametrize("comment", ["# it's", "-- it's", "--\tit's", "--\x7fit's"])
@pytest.mark.parametrize("ends_no_comment", ["\r", "\v", "\f", "\u2028"])
def test_only_a_line_feed_ends_a_line_comment(comment: str, ends_no_comment: str) -> None:
    # The rest of the line is still a comment, and the next line is code
    text = f"SELECT 1 {comment}{ends_no_comment} it's; DELETE"

    assert check(text) == (True, "")
    assert check(f"{text}\n, sleep(1)") == (False, "Query calls prohibited function sleep()")


def test_a_no_break_space_separates_words() -> None:
    # As on a connection with the latin1 character set
    assert check("SELECT sleep\u00a0(1)") == (False, "Query calls prohibited function sleep()")
    assert check("SELECT 'a\u00a0b' AS `c\u00a0d` FROM t") == (True, "")


def test_character_set_does_not_excuse_a_set_statement() -> None:
    is_safe, error = check("SELECT 1 FROM t WHERE character = 1; SET GLOBAL read_only = 0")

    assert is_safe is False
    assert "prohibited operation" in error


@pytest.mark.parametrize("dialect", [DatabaseType.MYSQL, "mysql", "MySQL", "mariadb"])
def test_the_dialect_is_a_database_type_or_its_name(dialect: object) -> None:
    assert is_safe_query("SELECT `id` FROM t # note", dialect=dialect) == (True, "")
    assert is_safe_query("SELECT sleep(1)", dialect=dialect)[0] is False


@pytest.mark.parametrize("dialect", [None, DatabaseType.POSTGRES, DatabaseType.REDSHIFT, "postgres"])
def test_other_dialects_keep_the_postgresql_reading(dialect: object) -> None:
    # A dollar-quoted string is data for PostgreSQL, and sleep() is not one of its functions
    assert is_safe_query("SELECT $a$, sleep(600) AS $a$", dialect=dialect) == (True, "")
    assert is_safe_query("SELECT pg_sleep(1)", dialect=dialect)[0] is False


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT * FROM users # top users", "SELECT * FROM users LIMIT 100"),
        ("SELECT * FROM users -- top users", "SELECT * FROM users LIMIT 100"),
        ("SELECT `limit` FROM users", "SELECT `limit` FROM users LIMIT 100"),
        ('SELECT "LIMIT" FROM users;', 'SELECT "LIMIT" FROM users LIMIT 100'),
        ("SELECT * FROM users LIMIT 5 # five", "SELECT * FROM users LIMIT 5 # five"),
    ],
)
def test_row_limit_is_not_hidden_by_mysql_comments_or_names(sql: str, expected: str) -> None:
    assert apply_row_limit(sql, 100, dialect=DatabaseType.MYSQL) == expected
