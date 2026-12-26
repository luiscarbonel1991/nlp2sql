"""The tokenizer of the read-only check splits a text into code, literals and comments as the servers do.

Each test sends a few thousand short SELECTs, built with a fixed seed from the pieces that
lexers treat specially: quotes, backslashes, comment marks, control characters and Unicode
spaces. Every text holds ``AS seen``. When the server answers with a column of that name,
it read the name as code, so the tokenizer must read it as code too, or refuse the text.
In a second kind of text the pieces stand between the name of a function that the check refuses
and its parenthesis: when the server runs the call, the check must have seen one.
The texts select constants and sleep for 0 seconds, on read-only sessions.
"""

import itertools
import random
from collections.abc import Callable, Iterator
from urllib.parse import urlsplit

import psycopg2
import pytest

from nlp2sql.core import sql_safety

pytestmark = pytest.mark.integration

SEED = 27
TEXTS = 2500
COLUMN = "seen"
# Enough texts must run, or the test says nothing
FEWEST_THAT_RUN = 50

CONTROL = [chr(code) for code in range(33)] + ["\x7f"]
SPACES = ["\x85", "\xa0", "\u2028", "\u3000", "\ufeff", "\r\n", "\n\r"]
QUOTES = {
    "'": "'",
    '"': '"',
    "`": "`",
    "E'": "'",
    "N'": "'",
    "_utf8'": "'",
    "\\'": "'",
    "$$": "$$",
    "$a$": "$a$",
    "/*": "*/",
    "[": "]",
}
PIECES = [
    *QUOTES,
    *("''", '""', "``", "\\", "\\\\", '\\"', "\\N", "U&'", 'U&"', "X'41'", "*/", "/*!", "/*M!", "/*+", "*/*", "/*/"),
    *("--", "-- ", "--x", "---", "#", "\r", "\n", "\r\n", "\v", "\f", "\t", " ", "\0", "\x01", "\x7f", "\xa0"),
    *("@", "@x", "@'", "1", "1e5", "0x4", "1.", ".5", "$1", "b", "é", "+", "-", "*", "(", ")", "{", "}", ";", ", 2"),
    # Numbers whose exponent has no digits, with and without a point
    *("1e", "1e-", "1.e", "1.0E", ".5e", "1.e+", "1.0e-", ".5E-"),
]
# Read as code by some of the servers and settings below, and too rare to wait for in the random texts
WRITTEN = (
    f"SELECT 1 AS\xa0{COLUMN}",
    f"SELECT 1, \\N{COLUMN}",
    f"SELECT 1 AS [a'], 7 AS {COLUMN}, 1 AS [b']",
    f"SELECT 1 AS a --\xa0'\n , 7 AS {COLUMN} --\xa0'",
    f"SELECT 1 1.e-- 1 AS a, 7 AS {COLUMN}",
    f"SELECT @t.5e-1.e-- 1 AS a, 7 AS {COLUMN}",
    f"SELECT @1e-1.e-- 1 AS a, 7 AS {COLUMN}",
    f"SELECT @t.5e-0x1.5e-- 1 AS a, 7 AS {COLUMN}",
    f"SELECT @t.5e-1e5.1e-- 1 AS a, 7 AS {COLUMN}",
    f"SELECT @t.5e-1.e5.1e-- 1 AS a, 7 AS {COLUMN}",
)
TAILS = ["", "", "\n", "-- ", "#", *(f"-- {closing}" for closing in dict.fromkeys(QUOTES.values()))]


def _quote_after_a_comment(rng: random.Random) -> Iterator[str]:
    """A comment, one odd character, an opening quote and one more character before the column."""
    combinations = list(itertools.product(["--", "-- ", "#", ""], CONTROL + SPACES, QUOTES, CONTROL + SPACES))
    for comment, first, quote, last in rng.sample(combinations, len(combinations)):
        yield f"SELECT 1 AS a {comment}{first}{quote}{last} , 7 AS {COLUMN} -- {QUOTES[quote]}"
        # The same with line ends, which decide where the comment stops
        for end in ("\n", "\r", "\r\n"):
            yield f"SELECT 1 AS a {comment}{first}{quote}{end} , 7 AS {COLUMN} -- {QUOTES[quote]}"


def _random_pieces(rng: random.Random) -> Iterator[str]:
    while True:
        before = "".join(rng.choices(PIECES, k=rng.randint(1, 4)))
        marker = rng.choice([f", 7 AS {COLUMN}", f"AS {COLUMN}"])
        yield f"SELECT 1{rng.choice([' AS a ', ' ', ', '])}{before}{marker}{rng.choice(TAILS)}"


def _calls(rng: random.Random, function: str, quote: str) -> Iterator[str]:
    """A call with pieces between the function's name, quoted or not, and the parenthesis."""
    while True:
        name = rng.choice([function, f"{quote}{function}{quote}"])
        yield f"SELECT {name}{''.join(rng.choices(PIECES, k=rng.randint(1, 3)))}(0) AS {COLUMN}"


def _texts() -> Iterator[str]:
    yield from WRITTEN
    for build in (_quote_after_a_comment, _random_pieces):
        yield from itertools.islice(build(random.Random(SEED)), TEXTS)  # noqa: S311 - not a secret


def _reads_the_column_as_code(sql: str, rules: sql_safety._Dialect) -> bool:
    try:
        tokens = sql_safety._tokenize(sql, rules)
    except sql_safety._UnreadableQueryError:
        return True  # refused, so it never runs
    return any(token.kind == "word" and token.text == COLUMN for token in tokens)


def _assert_read_like_the_server(columns: Callable[[str], list[str]], dialect: str, function: str, quote: str) -> None:
    rules = sql_safety._dialect_of(dialect)
    ran = [sql for sql in _texts() if COLUMN in columns(sql)]
    calls = itertools.islice(_calls(random.Random(SEED), function, quote), TEXTS)  # noqa: S311 - not a secret
    called = [sql for sql in calls if COLUMN in columns(sql)]

    assert min(len(ran), len(called)) >= FEWEST_THAT_RUN
    assert [sql for sql in ran if not _reads_the_column_as_code(sql, rules)] == []
    assert [sql for sql in called if sql_safety.is_safe_query(sql, dialect=dialect)[0]] == []


@pytest.mark.parametrize("strings", ["on", "off"])
def test_postgresql(postgres_available: str, strings: str) -> None:
    connection = psycopg2.connect(postgres_available)
    connection.set_session(readonly=True, autocommit=True)
    cursor = connection.cursor()
    cursor.execute("SET standard_conforming_strings = %s", (strings,))

    def columns(sql: str) -> list[str]:
        try:
            cursor.execute(sql)
        except (psycopg2.Error, ValueError):
            return []
        return [column.name for column in cursor.description or []]

    try:
        _assert_read_like_the_server(columns, "postgres", "pg_sleep", '"')
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("sql_mode", "charset"),
    [
        ("", "utf8mb4"),
        ("", "latin1"),
        ("ANSI_QUOTES,IGNORE_SPACE", "utf8mb4"),
        ("NO_BACKSLASH_ESCAPES", "utf8mb4"),
        ("MSSQL", "utf8mb4"),
    ],
)
def test_mysql_and_mariadb(mysql_available: str, sql_mode: str, charset: str) -> None:
    pymysql = pytest.importorskip("pymysql")
    if sql_mode == "MSSQL" and not mysql_available.startswith("mariadb"):
        pytest.skip("MySQL has no such sql_mode")
    parts = urlsplit(mysql_available)
    connection = pymysql.connect(
        host=parts.hostname,
        port=parts.port,
        user=parts.username,
        password=parts.password,
        database=parts.path.lstrip("/"),
        charset=charset,
        init_command="SET SESSION TRANSACTION READ ONLY",
    )
    cursor = connection.cursor()
    cursor.execute("SET SESSION sql_mode = %s", (sql_mode,))

    def columns(sql: str) -> list[str]:
        try:
            cursor.execute(sql)
        except (pymysql.MySQLError, UnicodeEncodeError):
            return []
        return [column[0] for column in cursor.description or []]

    try:
        _assert_read_like_the_server(columns, "mysql", "sleep", "`")
    finally:
        connection.close()
