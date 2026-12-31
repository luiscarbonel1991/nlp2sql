"""SQL safety constants and utilities — pure business logic, no external dependencies."""

from __future__ import annotations

import numbers
import re
import string
import unicodedata
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import NamedTuple

from .row_limit import DEFAULT_MAX_ROWS

# SQL patterns that are not allowed for security (read-only enforcement).
# Checked on the query's code only: literals, quoted names and comments are left out.
DANGEROUS_SQL_PATTERNS = [
    r"\bINSERT\b",
    r"\bUPDATE\b",
    r"\bDELETE\b",
    r"\bDROP\b",
    r"\bTRUNCATE\b",
    r"\bALTER\b",
    r"\bCREATE\b",
    r"\bGRANT\b",
    r"\bREVOKE\b",
    r"\bEXEC\b",
    r"\bEXECUTE\b",
    r"\bCALL\b",
    r"\bSET\b",
    r"\bCOPY\b",
    r"\bUNLOAD\b",
    r"\bVACUUM\b",
    # SELECT ... INTO creates a table
    r"\bINTO\b",
    # Shared row locks: a query that only reads must not lock the rows it reads, and a
    # read-only MySQL or MariaDB session takes them. FOR UPDATE and FOR NO KEY UPDATE are
    # refused by UPDATE above.
    r"\bFOR\s+SHARE\b",
    r"\bFOR\s+KEY\s+SHARE\b",
    r"\bLOCK\s+IN\s+SHARE\s+MODE\b",
]

# Functions of PostgreSQL and its own extensions that run SQL the check cannot see, or that
# act outside the query, where neither a read-only session nor a rollback undoes it on every
# version. One that only reads or computes stays out, and so does pg_notify(), which a
# rollback cancels. A quoted name ("pg_sleep") counts.
DANGEROUS_SQL_FUNCTIONS = [
    # SQL on another connection
    "dblink",
    "dblink_exec",
    "dblink_send_query",
    "dblink_connect",
    "dblink_connect_u",
    "dblink_open",
    "dblink_fetch",
    "dblink_close",
    # SQL in a string, or a cursor named in one
    "query_to_xml",
    "query_to_xml_and_xmlschema",
    "query_to_xmlschema",
    "cursor_to_xml",
    "cursor_to_xmlschema",
    "ts_stat",
    "ts_rewrite",
    "crosstab",
    "crosstab2",
    "crosstab3",
    "crosstab4",
    "connectby",
    "xpath_table",
    # Processes and settings of the server
    "pg_terminate_backend",
    "pg_cancel_backend",
    "pg_reload_conf",
    "set_config",
    "pg_log_backend_memory_contexts",
    "autoprewarm_start_worker",
    # Files and folders of the server
    "pg_read_file",
    "pg_read_binary_file",
    "pg_read_file_old",
    "pg_stat_file",
    "pg_ls_dir",
    "pg_ls_archive_statusdir",
    "pg_ls_logdir",
    "pg_ls_logicalmapdir",
    "pg_ls_logicalsnapdir",
    "pg_ls_replslotdir",
    "pg_ls_summariesdir",
    "pg_ls_tmpdir",
    "pg_ls_waldir",
    "pg_file_read",
    "pg_file_length",
    "pg_file_write",
    "pg_file_sync",
    "pg_file_rename",
    "pg_file_unlink",
    "pg_logdir_ls",
    "lo_import",
    "lo_export",
    "pg_rotate_logfile",
    "pg_rotate_logfile_old",
    "pg_logfile_rotate",
    "autoprewarm_dump_now",
    # Large objects: a read-only session refuses these since PostgreSQL 16 only
    "lo_creat",
    "lo_create",
    "lo_from_bytea",
    "lo_put",
    "lo_truncate",
    "lo_truncate64",
    "lo_unlink",
    "lowrite",
    # Sequences, and waits
    "setval",
    "nextval",
    "pg_sleep",
    "pg_sleep_for",
    "pg_sleep_until",
    # Advisory locks
    "pg_advisory_lock",
    "pg_advisory_lock_shared",
    "pg_advisory_unlock",
    "pg_advisory_unlock_all",
    "pg_advisory_unlock_shared",
    "pg_advisory_xact_lock",
    "pg_advisory_xact_lock_shared",
    "pg_try_advisory_lock",
    "pg_try_advisory_lock_shared",
    "pg_try_advisory_xact_lock",
    "pg_try_advisory_xact_lock_shared",
    # Write-ahead log, recovery and backups
    "pg_logical_emit_message",
    "pg_create_restore_point",
    "pg_switch_wal",
    "pg_log_standby_snapshot",
    "pg_promote",
    "pg_wal_replay_pause",
    "pg_wal_replay_resume",
    "pg_backup_start",
    "pg_backup_stop",
    "pg_start_backup",
    "pg_stop_backup",
    # Replication slots and origins
    "pg_create_physical_replication_slot",
    "pg_create_logical_replication_slot",
    "pg_copy_physical_replication_slot",
    "pg_copy_logical_replication_slot",
    "pg_drop_replication_slot",
    "pg_replication_slot_advance",
    "pg_logical_slot_get_changes",
    "pg_logical_slot_get_binary_changes",
    "pg_sync_replication_slots",
    "pg_replication_origin_create",
    "pg_replication_origin_drop",
    "pg_replication_origin_advance",
    "pg_replication_origin_session_setup",
    "pg_replication_origin_session_reset",
    "pg_replication_origin_xact_setup",
    "pg_replication_origin_xact_reset",
    # Statistics resets
    "pg_stat_reset",
    "pg_stat_reset_shared",
    "pg_stat_reset_slru",
    "pg_stat_reset_single_table_counters",
    "pg_stat_reset_single_function_counters",
    "pg_stat_reset_replication_slot",
    "pg_stat_reset_subscription_stats",
    "pg_stat_reset_backend_stats",
    "pg_stat_statements_reset",
    # Upkeep of an index or a table, which a rollback keeps
    "brin_summarize_new_values",
    "brin_summarize_range",
    "brin_desummarize_range",
    "gin_clean_pending_list",
    "heap_force_freeze",
    "heap_force_kill",
    "pg_truncate_visibility_map",
]

# MySQL and MariaDB, on top of the lists above
MYSQL_DANGEROUS_SQL_PATTERNS = [
    # SELECT ... INTO OUTFILE / DUMPFILE writes a file on the database server
    r"\bOUTFILE\b",
    r"\bDUMPFILE\b",
    # MariaDB: NEXT VALUE FOR seq advances a sequence
    r"\bNEXT\s+VALUE\b",
]

MYSQL_DANGEROUS_SQL_FUNCTIONS = [
    "load_file",
    "sleep",
    "benchmark",
    "get_lock",
    "release_lock",
    "release_all_locks",
    "is_free_lock",
    "is_used_lock",
    "master_pos_wait",
    "source_pos_wait",
    "master_gtid_wait",
    "wait_for_executed_gtid_set",
    "wait_until_sql_thread_after_gtids",
    "lastval",
    "sys_exec",
    "sys_eval",
]

ALLOWED_QUERY_PREFIXES = ("SELECT", "WITH", "EXPLAIN")

# Statements that change data, the schema or permissions: a query rejected with one of
# them asked for a write, which no new query can make allowed. has_write_keyword skips
# the reads that use two of them, row locks such as FOR UPDATE and MySQL's INSERT()
# string function, and any of them used as a name: an alias (AS drop), part of a
# qualified name (t.update) or an alias used again (ORDER BY drop).
_WRITE_KEYWORDS = ("INSERT", "UPDATE", "DELETE", "MERGE", "DROP", "TRUNCATE", "ALTER", "CREATE", "GRANT", "REVOKE")
_WRITE_KEYWORD = re.compile(rf"\b({'|'.join(_WRITE_KEYWORDS)})\b", re.IGNORECASE)

# Kept for code that imports it. apply_row_limit no longer lowers a limit to it.
MAX_QUERY_ROWS = 1000
# The default limit of the repositories' execute_query()
DEFAULT_QUERY_ROWS = DEFAULT_MAX_ROWS

# A LIMIT, FETCH or OFFSET of the outer query: a second LIMIT after it is a syntax error,
# or would change what the query returns
_LIMIT_WORDS = frozenset({"LIMIT", "FETCH", "OFFSET"})
# Row locks (FOR UPDATE, FOR SHARE, MySQL's LOCK IN SHARE MODE): MySQL and MariaDB refuse
# a LIMIT after them. MariaDB 11.4 parses one after FOR SYSTEM_TIME, but FOR is not told
# apart, so such a query gets no LIMIT and is cut while reading
_AFTER_LIMIT_WORDS = frozenset({"FOR", "LOCK"})
# MariaDB's SELECT ... PROCEDURE ANALYSE(): its LIMIT goes before PROCEDURE. A reserved
# word in MySQL and MariaDB only: PostgreSQL allows a column named procedure.
_MYSQL_AFTER_LIMIT_WORDS = frozenset({"PROCEDURE"})
# A LIMIT after a set operation applies to all of it, whatever its parts hold
_SET_OPERATIONS = frozenset({"UNION", "INTERSECT", "EXCEPT"})

# PostgreSQL's whitespace. Other Unicode spaces are identifier characters to it.
_WHITESPACE = " \t\n\r\f\v"
_LINE_END = re.compile(r"[\r\n]")
# A NUL ends the text for some drivers and servers and not for others, and half a surrogate
# pair is not a character: no server reads them the way Python does
_NOT_TEXT = re.compile("[\0\ud800-\udfff]")
_NUMBER = re.compile(r"(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
# A number with a point and an exponent without digits: 1.e, 1.0e+ or .5E
_EMPTY_EXPONENT = re.compile(r"(?:[0-9]+\.[0-9]*|\.[0-9]+)[eE](?![+-]?[0-9])")
# The same after a number with a signed exponent: MySQL reads t.5e-1.e as t.5e - 1.e, and
# t.5e-1e5.1e as t.5e - 1e5 .1e
_EMPTY_EXPONENT_AFTER_A_SIGN = re.compile(
    r"(?:[0-9]+\.?[0-9]*|\.[0-9]+)[eE][+-][0-9]+(?:\.|\.?[eE][0-9]+\.[0-9]+)[eE](?![+-]?[0-9])"
)
_DIGITS = re.compile(r"[0-9]+")
_DASHES_BEFORE_NON_ASCII = re.compile(r"--(?=[^\x00-\x7f])")
_DOLLAR_QUOTE = re.compile(r"\$(?:[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_\u0080-\U0010ffff]*)?\$")
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


@dataclass(frozen=True)
class _Dialect:
    """How a server splits a query into literals, names, comments and code."""

    patterns: tuple[str, ...]
    functions: frozenset[str]
    whitespace: str = _WHITESPACE
    # What ends a -- or # comment
    line_end: re.Pattern[str] = _LINE_END
    # $tag$...$tag$ is a string literal. Where it is not, its content is code.
    dollar_quotes: bool = True
    # "..." can be a string with backslash escapes (MySQL) or a name (ANSI_QUOTES)
    double_quoted_strings: bool = False
    backtick_names: bool = False
    hash_comments: bool = False
    # MySQL: -- starts a comment only before whitespace, so 5--1 is 5 - (-1)
    dash_comment_needs_space: bool = False
    # Characters with no meaning outside literals and names, or one that depends on the
    # server: MariaDB reads \N as NULL and, with sql_mode MSSQL, [a b] as a name
    refused_symbols: str = ""
    # Whether an exponent without digits is refused: MariaDB finds an error there, MySQL reads on
    exponent_needs_digits: bool = False
    # A name after a dot can be a function
    calls_after_a_dot: bool = False
    # /*! ... */ and /*M! ... */ are run as code, /*+ ... */ can change session settings
    comments_that_run: tuple[str, ...] = ()
    # CHARACTER SET names an encoding (CAST(x AS CHAR CHARACTER SET utf8mb4)); it sets nothing
    character_set_clause: bool = False
    # INSERT(str, pos, len, newstr) is a string function
    insert_function: bool = False


_POSTGRES = _Dialect(
    patterns=tuple(DANGEROUS_SQL_PATTERNS),
    functions=frozenset(DANGEROUS_SQL_FUNCTIONS),
    calls_after_a_dot=True,
)
_MYSQL = _Dialect(
    patterns=(*DANGEROUS_SQL_PATTERNS, *MYSQL_DANGEROUS_SQL_PATTERNS),
    functions=frozenset(DANGEROUS_SQL_FUNCTIONS) | frozenset(MYSQL_DANGEROUS_SQL_FUNCTIONS),
    # A no-break space is a space on a latin1 connection. On a utf8mb4 one it is part of a
    # name, which nobody means outside quotes
    whitespace=_WHITESPACE + "\u00a0",
    line_end=re.compile("\n"),
    dollar_quotes=False,
    double_quoted_strings=True,
    backtick_names=True,
    hash_comments=True,
    dash_comment_needs_space=True,
    refused_symbols="\\[",
    exponent_needs_digits=True,
    comments_that_run=("/*!", "/*M!", "/*+"),
    character_set_clause=True,
    insert_function=True,
)


def _dialect_of(dialect: object) -> _Dialect:
    """Rules for a DatabaseType or its name. Anything but MySQL is read as PostgreSQL."""
    name = getattr(dialect, "value", dialect)
    return _MYSQL if isinstance(name, str) and name.lower() in ("mysql", "mariadb") else _POSTGRES


class _Token(NamedTuple):
    kind: str  # word, number, symbol, string, identifier or comment
    text: str  # for an identifier, its name without the quotes
    start: int
    end: int


class _UnreadableQueryError(ValueError):
    """The check cannot be sure where a literal or comment ends the way the server would."""


def _is_word_start(ch: str) -> bool:
    # Like PostgreSQL: a letter, an underscore or any non-ASCII character
    return ch == "_" or not ch.isascii() or ch.isalpha()


def _is_digit(ch: str) -> bool:
    return ch.isascii() and ch.isdigit()


def _is_word_char(ch: str) -> bool:
    return _is_word_start(ch) or _is_digit(ch) or ch == "$"


def _quote_end(sql: str, start: int, *, backslash_escapes: bool) -> int | None:
    quote = sql[start]
    i = start + 1
    while i < len(sql):
        if backslash_escapes and sql[i] == "\\":
            i += 2
        elif sql[i] == quote:
            if not sql.startswith(quote, i + 1):
                return i + 1
            i += 2  # '' is a quote inside the literal
        else:
            i += 1
    return None


def _string_end(sql: str, start: int) -> int:
    # Whether a backslash escapes the next character depends on the server and its settings
    # (standard_conforming_strings, E'' strings, Redshift, MySQL's NO_BACKSLASH_ESCAPES and,
    # for "...", ANSI_QUOTES). A literal whose end depends on
    # that could hide code from the check, so it must end in the same place either way.
    plain = _quote_end(sql, start, backslash_escapes=False)
    escaped = _quote_end(sql, start, backslash_escapes=True)
    if plain is None and escaped is None:
        raise _UnreadableQueryError("Query has an unterminated string literal")
    if plain != escaped:
        raise _UnreadableQueryError("String literal with a backslash before a quote is ambiguous; escape quotes as ''")
    return plain


def _literal_end(sql: str, start: int, dialect: _Dialect) -> int | None:
    """End of the '...' or $tag$...$tag$ literal at ``start``, or None if none starts there."""
    if sql[start] == "'":
        return _string_end(sql, start)
    dollar = _DOLLAR_QUOTE.match(sql, start) if dialect.dollar_quotes else None
    if not dollar:
        return None
    close = sql.find(dollar.group(), dollar.end())
    if close == -1:
        raise _UnreadableQueryError("Query has an unterminated dollar-quoted string")
    return close + len(dollar.group())


def _starts_line_comment(sql: str, start: int, dialect: _Dialect) -> bool:
    """Whether a # or -- comment starts at ``start``.

    MySQL wants whitespace, a control character or the end of the text after --. Which
    characters outside ASCII are one depends on the connection's character set.
    """
    if dialect.hash_comments and sql[start] == "#":
        return True
    if not sql.startswith("--", start):
        return False
    after = sql[start + 2 : start + 3]
    if not dialect.dash_comment_needs_space or after == "":
        return True
    if not after.isascii():
        raise _UnreadableQueryError("-- must be followed by a space to start a comment")
    return after in _WHITESPACE or not after.isprintable()


def _comment_end(sql: str, start: int, dialect: _Dialect) -> int | None:
    """End of the line or /* */ comment at ``start``, or None if none starts there."""
    if _starts_line_comment(sql, start, dialect):
        line_end = dialect.line_end.search(sql, start)
        return line_end.start() if line_end else len(sql)
    if not sql.startswith("/*", start):
        return None
    if sql.startswith(dialect.comments_that_run, start):
        raise _UnreadableQueryError("Comments that the server runs (/*! */, /*M! */, /*+ */) are not allowed")
    close = sql.find("*/", start + 2)
    if close == -1:
        raise _UnreadableQueryError("Query has an unterminated comment")
    # PostgreSQL nests comments, other servers end at the first */
    if "/*" in sql[start + 2 : close]:
        raise _UnreadableQueryError("Nested comments are not allowed")
    return close + 2


def _quoted_name_end(sql: str, start: int) -> int:
    end = _quote_end(sql, start, backslash_escapes=False)
    if end is None:
        raise _UnreadableQueryError("Query has an unterminated quoted identifier")
    return end


def _name_token(sql: str, start: int, dialect: _Dialect) -> _Token | None:
    """The "name" or `name` at ``start``, or None if none starts there."""
    quote = sql[start]
    if quote == '"':
        # Where "..." can also be a string, it must end in the same place read either way.
        # It stays a name for the check, so "sleep"(1) is still a call.
        end = _string_end(sql, start) if dialect.double_quoted_strings else _quoted_name_end(sql, start)
    elif quote == "`" and dialect.backtick_names:
        end = _quoted_name_end(sql, start)
    else:
        return None
    return _Token("identifier", sql[start + 1 : end - 1].replace(quote * 2, quote), start, end)


def _follows_a_name(tokens: list[_Token], start: int) -> bool:
    """Whether an unquoted name ends right before ``start``: MySQL reads t.1er as the column 1er of t.

    Not after `t`, where it reads .1er as a number, nor after 0xFF or 0b1.
    """
    if not tokens or tokens[-1].kind != "word" or tokens[-1].end != start:
        return False
    if len(tokens) == 1 or tokens[-2].kind != "number" or tokens[-2].end != tokens[-1].start:
        return True
    # A number and a word that touch are a name, such as 2024_sales
    return re.search(r"(?:^|[+-])0$", tokens[-2].text) is None or tokens[-1].text[0] not in "xXbB"


def _number_end(sql: str, start: int, dialect: _Dialect, *, after_a_name: bool) -> int:
    if dialect.exponent_needs_digits and (
        _EMPTY_EXPONENT_AFTER_A_SIGN.match(sql, start) or (not after_a_name and _EMPTY_EXPONENT.match(sql, start))
    ):
        raise _UnreadableQueryError("A number has an exponent without digits")
    # A number ends where a word starts: in "1INTO", INTO is a keyword
    return _NUMBER.match(sql, start).end()


def _word_end(sql: str, start: int, dialect: _Dialect) -> int:
    end = start + 1
    while end < len(sql) and _is_word_char(sql[end]) and sql[end] not in dialect.whitespace:
        end += 1
    # U&"d\0061ta" spells a name with escapes the check would have to decode
    if sql[start:end].upper() == "U" and sql.startswith('&"', end):
        raise _UnreadableQueryError("Unicode-escaped identifiers are not allowed")
    return end


def _tokenize(sql: str, dialect: _Dialect = _POSTGRES) -> list[_Token]:
    """Split a query the way the server's lexer does, as far as the safety check needs.

    Raises:
        _UnreadableQueryError: A literal, quoted name or comment is unterminated, or the
            text could be read differently by another server.
    """
    if _NOT_TEXT.search(sql):
        raise _UnreadableQueryError("Query has a NUL or half a surrogate pair")
    tokens: list[_Token] = []
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch in dialect.whitespace:
            i += 1
            continue
        if (end := _comment_end(sql, i, dialect)) is not None:
            token = _Token("comment", sql[i:end], i, end)
        elif (end := _literal_end(sql, i, dialect)) is not None:
            token = _Token("string", sql[i:end], i, end)
        elif (name := _name_token(sql, i, dialect)) is not None:
            token = name
        elif _is_digit(ch) or (ch == "." and _is_digit(sql[i + 1 : i + 2])):
            end = _number_end(sql, i, dialect, after_a_name=_follows_a_name(tokens, i))
            token = _Token("number", sql[i:end], i, end)
        elif _is_word_start(ch):
            end = _word_end(sql, i, dialect)
            token = _Token("word", sql[i:end], i, end)
        elif ch in dialect.refused_symbols:
            raise _UnreadableQueryError(f"{ch} is not allowed outside a string or a quoted name")
        else:
            token = _Token("symbol", ch, i, i + 1)
        tokens.append(token)
        i = token.end
    return tokens


def _is_character_set(previous: _Token | None, token: _Token) -> bool:
    return (
        token.kind == "word"
        and token.text.upper() == "SET"
        and previous is not None
        and previous.kind == "word"
        and previous.text.upper() == "CHARACTER"
    )


def _code_text(code: list[_Token], dialect: _Dialect) -> str:
    """The code with literals as '' and quoted names as "", so 'please DELETE my account' is data."""
    parts = []
    for previous, token in zip([None, *code], code, strict=False):
        if token.kind == "string":
            parts.append("''")
        elif token.kind == "identifier":
            parts.append('""')
        elif not (dialect.character_set_clause and _is_character_set(previous, token)):
            parts.append(token.text)
    return " ".join(parts)


def _shows_something(text: str) -> bool:
    """Whether ``text`` has a character that is neither whitespace nor a format character."""
    return any(not ch.isspace() and unicodedata.category(ch) != "Cf" for ch in text)


def has_statement(sql: str, *, dialect: object = None) -> bool:
    """Whether ``sql`` holds anything but whitespace and comments.

    An empty answer, or one with only comments, is not a query: the model wrote no SQL.
    Characters that show nothing count as whitespace: Unicode spaces such as a no-break
    space, and format characters such as a zero-width space or a byte-order mark.
    PostgreSQL reads them as part of a name, but no query is made of them alone.
    Text the check cannot read, such as ``I can't answer`` (an unterminated literal),
    counts as a statement, and so does any query that can run.

    Args:
        sql: The text the model gave as SQL.
        dialect: The DatabaseType of the server, or its name, as in is_safe_query:
            ``# text`` is a comment under MySQL rules only.
    """
    try:
        tokens = _tokenize(sql, _dialect_of(dialect))
    except _UnreadableQueryError:
        return True
    # The token's text as written: a quoted name keeps its quotes
    return any(token.kind != "comment" and _shows_something(sql[token.start : token.end]) for token in tokens)


def _key_text(previous: _Token | None, token: _Token) -> str:
    """A word without the case of its letters A to Z; any other token as written.

    A word right after a number is part of it, as the xFF of 0xFF, and keeps its case:
    MySQL reads 0XFF as a name. PostgreSQL folds no other letter of an unquoted name in a
    UTF-8 database, so Ñame and ñame are two columns.
    """
    if token.kind != "word" or (previous is not None and previous.kind == "number" and previous.end == token.start):
        return token.text
    return token.text.translate(_ASCII_LOWER)


def statement_key(sql: str, *, dialect: object = None) -> tuple[tuple[str, str], ...]:
    """What two queries share when they are the same statement: their tokens.

    Comments, whitespace and trailing semicolons do not count, so the query that comes back
    with a comment added or its lines broken differently has the key of the query before.
    Neither does the case of a keyword or an unquoted name, so ``select id`` has the key of
    ``SELECT ID``. Everything else counts as written: the content of a literal or a quoted
    name, and a number. Text that the tokenizer cannot read is compared with its runs of
    whitespace made one space, case included.

    Args:
        sql: The SQL query.
        dialect: The DatabaseType of the server, or its name, as in is_safe_query.
    """
    try:
        tokens = _tokenize(sql, _dialect_of(dialect))
    except _UnreadableQueryError:
        return (("text", " ".join(sql.split())),)
    code = [
        (token.kind, _key_text(previous, token))
        for previous, token in zip([None, *tokens], tokens, strict=False)
        if token.kind != "comment"
    ]
    while code and code[-1] == ("symbol", ";"):
        code.pop()
    return tuple(code)


def _is_word(token: _Token | None, *words: str) -> bool:
    return token is not None and token.kind == "word" and token.text.upper() in words


def _is_symbol(token: _Token | None, symbol: str) -> bool:
    return token is not None and token.kind == "symbol" and token.text == symbol


def _writes(previous: _Token | None, token: _Token, following: _Token | None, dialect: _Dialect) -> bool:
    """Whether the code token ``token`` has a write keyword that is not part of a read."""
    if token.kind != "word":
        return False
    for match in _WRITE_KEYWORD.finditer(token.text):
        keyword = match.group(1).upper()
        # SELECT ... FOR UPDATE and FOR NO KEY UPDATE lock rows, they do not change them
        if keyword == "UPDATE" and _is_word(previous, "FOR", "KEY"):
            continue
        # MySQL's INSERT(str, pos, len, newstr) returns a string
        if keyword == "INSERT" and dialect.insert_function and _is_symbol(following, "("):
            continue
        return True
    return False


def _starts_statement(before: _Token | None, previous: _Token | None) -> bool:
    """Whether a statement can start after the code tokens ``before`` and ``previous``.

    First in the query, after ``;``, after ``)`` (``WITH ... ) DELETE``, ``EXPLAIN (ANALYZE)
    DELETE``), at the start of a CTE (``AS (DELETE``, ``AS MATERIALIZED (DELETE``) and after
    EXPLAIN, ANALYZE (or ANALYSE) or VERBOSE. Not after any other ``(``: ``MAX(drop)`` uses
    a name.
    """
    if previous is None or _is_symbol(previous, ";") or _is_symbol(previous, ")"):
        return True
    if _is_symbol(previous, "("):
        return _is_word(before, "AS", "MATERIALIZED")
    return _is_word(previous, "EXPLAIN", "ANALYZE", "ANALYSE", "VERBOSE")


def _is_name(
    before: _Token | None, previous: _Token | None, token: _Token, following: _Token | None, aliases: set[str]
) -> bool:
    """Whether the word ``token`` is used as a name, not as a keyword.

    Part of a qualified name (``t.update``, ``drop.col``), or a word the query defines with
    AS, where no statement can start: right after AS (``a - b AS drop``) and where it is
    used again (``ORDER BY drop``). In ``SELECT 1 AS delete; DELETE FROM t`` the second
    DELETE writes.
    """
    if _is_symbol(previous, ".") or _is_symbol(following, "."):
        return True
    return token.text.upper() in aliases and not _starts_statement(before, previous)


def has_write_keyword(sql: str, *, dialect: object = None) -> bool:
    """Whether the code of ``sql`` has a keyword of a statement that writes.

    INSERT, UPDATE, DELETE, MERGE, DROP, TRUNCATE, ALTER, CREATE, GRANT or REVOKE, read the
    way is_safe_query reads a query: a word inside a literal, a quoted name or a comment
    does not count. Nor does UPDATE right after the word FOR or KEY (``SELECT ... FOR
    UPDATE``, ``FOR NO KEY UPDATE``), or, under MySQL rules, INSERT right before ``(``
    (the ``INSERT()`` string function): those are reads. Nor does one of these words used
    as a name: an alias (``a - b AS drop``), part of a qualified name (``t.update``,
    ``drop.col``), or a word the query defines with AS, used again where no statement can
    start (``ORDER BY drop``). A statement can start first, after ``;`` or ``)``, at the
    start of a CTE (``AS (DELETE``) and after EXPLAIN, ANALYZE (or ANALYSE) or VERBOSE, so
    the second DELETE of ``SELECT 1 AS delete; DELETE FROM t`` counts. Text with a
    literal, quoted name or comment whose end is not sure does not count. A write with none
    of these keywords, such as ``SELECT ... INTO`` or MySQL's ``REPLACE INTO``, has none.

    Args:
        sql: The SQL query.
        dialect: The DatabaseType of the server, or its name, as in is_safe_query.
    """
    rules = _dialect_of(dialect)
    # A query that is_safe_query refuses for one of these still shows its keywords. A -- right
    # before a character that is not ASCII is refused too: here it starts a comment
    readable = replace(rules, refused_symbols="", exponent_needs_digits=False)
    text = _DASHES_BEFORE_NON_ASCII.sub("-- ", _NOT_TEXT.sub(" ", sql))
    try:
        tokens = _tokenize(text, readable)
    except _UnreadableQueryError:
        return False
    code = [token for token in tokens if token.kind != "comment"]
    # The names the query gives with AS, quoted or not: ORDER BY drop can use AS "drop"
    aliases = {
        name.text.upper() for as_, name in pairwise(code) if _is_word(as_, "AS") and name.kind in ("word", "identifier")
    }
    padded = [None, None, *code, None]
    return any(
        _writes(previous, token, following, rules) and not _is_name(before, previous, token, following, aliases)
        for before, previous, token, following in zip(padded[:-3], padded[1:-2], code, padded[3:], strict=True)
    )


def is_safe_query(sql: str, *, dialect: object = None) -> tuple[bool, str]:
    """Check if a SQL query is safe to execute (read-only).

    The query is split into tokens first, so keywords, function names and semicolons
    inside string literals ('...', E'...', $$...$$), quoted names and comments do not count,
    and nothing a literal could hide is missed. Queries the check cannot read the way
    every supported server would are rejected. So are row locks (FOR UPDATE, FOR NO KEY
    UPDATE, FOR SHARE, FOR KEY SHARE, LOCK IN SHARE MODE): a read must not lock rows.

    Args:
        sql: The SQL query to validate.
        dialect: The DatabaseType of the server, or its name. MySQL and MariaDB read
            quotes, comments and ``$`` differently, and have their own functions to
            prohibit. Anything else, and None, is read as PostgreSQL.

    Returns:
        Tuple of (is_safe, error_message).
    """
    rules = _dialect_of(dialect)
    try:
        tokens = _tokenize(sql, rules)
    except _UnreadableQueryError as exc:
        return False, str(exc)
    code = [token for token in tokens if token.kind != "comment"]

    if not code or code[0].kind != "word" or code[0].text.upper() not in ALLOWED_QUERY_PREFIXES:
        return False, "Only SELECT, WITH, or EXPLAIN queries are allowed"

    code_text = _code_text(code, rules)
    for pattern in rules.patterns:
        if re.search(pattern, code_text, re.IGNORECASE):
            return False, "Query contains prohibited operation"

    for previous, current, following in zip([None, *code], code, [*code[1:], None], strict=False):
        is_call = _is_symbol(following, "(") or (rules.calls_after_a_dot and _is_symbol(previous, "."))
        if is_call and current.kind in ("word", "identifier") and current.text.lower() in rules.functions:
            return False, f"Query calls prohibited function {current.text.lower()}()"

    # Check for multiple statements (SQL injection protection); a trailing ; is fine
    while code and code[-1].kind == "symbol" and code[-1].text == ";":
        code.pop()
    if any(token.kind == "symbol" and token.text == ";" for token in code):
        return False, "Multiple SQL statements are not allowed"

    return True, ""


def _code_of(sql: str, rules: _Dialect) -> list[_Token] | None:
    """The tokens of ``sql`` without comments and trailing semicolons; None if unreadable."""
    try:
        tokens = _tokenize(sql, rules)
    except _UnreadableQueryError:
        return None
    code = [token for token in tokens if token.kind != "comment"]
    while code and _is_symbol(code[-1], ";"):
        code.pop()
    return code


def _is_keyword(code: list[_Token], index: int) -> bool:
    """Whether the token at ``index`` is a word that is not the second part of a.name."""
    return code[index].kind == "word" and not (index and _is_symbol(code[index - 1], "."))


def _depths(code: list[_Token]) -> list[int] | None:
    """How many parentheses each token is inside; None when they do not match.

    A parenthesis has the depth of the code around it, so the outer query is depth 0.
    """
    depths: list[int] = []
    depth = 0
    for token in code:
        if _is_symbol(token, ")"):
            depth -= 1
            if depth < 0:
                return None
        depths.append(depth)
        if _is_symbol(token, "("):
            depth += 1
    return depths if depth == 0 else None


def _limits_the_rows(code: list[_Token], index: int, stop_words: frozenset[str]) -> bool:
    """Whether the outer-query token at ``index`` limits the rows or must come after a LIMIT."""
    if not _is_keyword(code, index):
        return False
    word = code[index].text.upper()
    # SELECT TOP n (Redshift) is a limit, and no LIMIT can follow it
    return word in stop_words or (
        word == "TOP" and index > 0 and _is_word(code[index - 1], "SELECT", "DISTINCT", "ALL")
    )


def _body_in_parentheses(code: list[_Token], depths: list[int]) -> bool:
    """Whether the body of the query is one query in parentheses, alone or before an ORDER BY.

    (SELECT ...), WITH x AS (...) (SELECT ...) and WITH x AS (...) (SELECT ... LIMIT 5)
    ORDER BY a: PostgreSQL puts a LIMIT after it into the query in the parentheses, which
    can have one already ("multiple LIMIT clauses not allowed"). A set operation (UNION,
    INTERSECT, EXCEPT) of queries in parentheses is a query of its own and takes a LIMIT.
    """
    outer = [index for index, depth in enumerate(depths) if depth == 0]
    # The body starts at the start, or right after the ")" of the last CTE
    starts_in_parentheses = any(
        _is_symbol(code[index], "(") and (index == 0 or _is_symbol(code[index - 1], ")")) for index in outer
    )
    return starts_in_parentheses and not any(
        _is_keyword(code, index) and code[index].text.upper() in _SET_OPERATIONS for index in outer
    )


def _outer_code(sql: str, rules: _Dialect) -> tuple[list[_Token], list[int]] | None:
    """The code of ``sql`` and how many parentheses each token is inside.

    None for EXPLAIN and when in doubt: text the check cannot read and parentheses that do
    not match.
    """
    code = _code_of(sql, rules)
    if not code or _is_word(code[0], "EXPLAIN"):
        return None
    depths = _depths(code)
    if depths is None:
        return None
    return code, depths


def _limit_position(sql: str, dialect: object) -> int | None:
    """Where `` LIMIT n`` goes in ``sql``, or None when it cannot be appended.

    None when in doubt: a LIMIT that is not appended only costs speed (the repositories
    still stop reading at the cap), a second LIMIT is a syntax error.
    """
    rules = _dialect_of(dialect)
    outer = _outer_code(sql, rules)
    if outer is None:
        return None
    code, depths = outer
    stop_words = _LIMIT_WORDS | _AFTER_LIMIT_WORDS | (_MYSQL_AFTER_LIMIT_WORDS if rules is _MYSQL else frozenset())
    # Only the outer query counts: a LIMIT inside a CTE or a subquery bounds that part
    if any(depth == 0 and _limits_the_rows(code, index, stop_words) for index, depth in enumerate(depths)):
        return None
    if _body_in_parentheses(code, depths):
        return None
    # After the last token, so a trailing semicolon or -- comment cannot swallow the LIMIT
    return code[-1].end


def can_append_limit(sql: str, *, dialect: object = None) -> bool:
    """Whether ``sql LIMIT n`` is the same query with at most n rows, read as the server reads it.

    False when the outer query (outside every parenthesis) has a LIMIT, FETCH or OFFSET,
    a row lock, MariaDB's FOR SYSTEM_TIME, Redshift's SELECT TOP or, under MySQL rules,
    PROCEDURE; for EXPLAIN; when the body is one query in parentheses, alone or before an
    ORDER BY, and not part of a UNION, INTERSECT or EXCEPT; and when the check
    cannot read the query or its parentheses do not match. A LIMIT inside a CTE or a
    subquery, a literal, a quoted name or a comment does not count, and neither does a
    word after a dot (``t.offset``).

    Args:
        sql: The SQL query.
        dialect: The DatabaseType of the server, or its name, as in is_safe_query.
    """
    return _limit_position(sql, dialect) is not None


def _whole_number(token: _Token) -> int | None:
    """The value of a number written in digits only, such as 10 or 007; None for 1.5 or 1e3.

    None too for more digits than int() reads (4300 by default), which it refuses with a
    ValueError.
    """
    if token.kind != "number" or not _DIGITS.fullmatch(token.text):
        return None
    try:
        return int(token.text)
    except ValueError:
        return None


def _fetch_count(clause: list[_Token]) -> int | None:
    """The count of FIRST|NEXT [n] ROW|ROWS ONLY, the words after FETCH; 1 without n.

    None for anything else, such as WITH TIES, which can return more than n rows.
    """
    if len(clause) == 3:  # noqa: PLR2004 - FIRST ROW ONLY
        first, rows, only = clause
        count = 1
    elif len(clause) == 4:  # noqa: PLR2004 - FIRST n ROWS ONLY
        first, number, rows, only = clause
        count = _whole_number(number)
    else:
        return None
    if _is_word(first, "FIRST", "NEXT") and _is_word(rows, "ROW", "ROWS") and _is_word(only, "ONLY"):
        return count
    return None


def _limit_clauses(code: list[_Token], depths: list[int], rules: _Dialect) -> dict[str, list[_Token]] | None:
    """The LIMIT, FETCH and OFFSET clauses that end the outer query: the tokens after each word.

    Each clause runs from its word to the next one. None when there is none, when one comes
    twice, when the code holds two statements (a ; that is not the last token, before the
    clauses or after them) and when a row lock or, under MySQL rules, PROCEDURE follows them.
    """
    starts = [
        index
        for index, depth in enumerate(depths)
        if depth == 0 and _is_keyword(code, index) and code[index].text.upper() in _LIMIT_WORDS
    ]
    after_limit = _AFTER_LIMIT_WORDS | (_MYSQL_AFTER_LIMIT_WORDS if rules is _MYSQL else frozenset())
    # A LIMIT of the second statement does not bound the first one
    if not starts or any(_is_symbol(token, ";") for token in code):
        return None
    if any(
        depths[index] == 0 and _is_keyword(code, index) and code[index].text.upper() in after_limit
        for index in range(starts[0], len(code))
    ):
        return None
    clauses: dict[str, list[_Token]] = {}
    for start, end in pairwise([*starts, len(code)]):
        word = code[start].text.upper()
        if word in clauses:
            return None
        clauses[word] = code[start + 1 : end]
    return clauses


def literal_outer_limit(sql: str, *, dialect: object = None) -> int | None:
    """How many rows the outer query's own LIMIT or FETCH allows, when it says so in digits.

    10 for ``LIMIT 10``, ``LIMIT 10 OFFSET m`` and ``OFFSET m LIMIT 10``, whatever the
    offset m, and for ``[OFFSET m ROWS] FETCH FIRST|NEXT 10 ROW|ROWS ONLY``; 1 for
    ``FETCH FIRST ROW ONLY``; 0 for ``LIMIT 0``. Comments, the case of the words and
    trailing semicolons do not count. Only the outer query counts, as in can_append_limit,
    and these clauses must end it.

    None when in doubt: no LIMIT or FETCH outside every parenthesis (one in a CTE, a
    subquery or a body in parentheses does not count); a count that is not a whole number
    written in digits (``LIMIT ALL``, ``LIMIT NULL``, a parameter, an expression, a value
    in parentheses, a cast, a string, a decimal, an exponent) or has more digits than
    int() reads; ``FETCH ... WITH TIES``, which can return more rows; an OFFSET alone; two
    statements; a row lock or anything else after the count; EXPLAIN; and SQL the check
    cannot read.

    Args:
        sql: The SQL query.
        dialect: The DatabaseType of the server, or its name, as in is_safe_query.
    """
    rules = _dialect_of(dialect)
    outer = _outer_code(sql, rules)
    clauses = None if outer is None else _limit_clauses(*outer, rules)
    # Any offset: it changes which rows come back, not how many
    if clauses is None or clauses.get("OFFSET") == [] or ("LIMIT" in clauses and "FETCH" in clauses):
        return None
    if "LIMIT" in clauses:
        limit = clauses["LIMIT"]
        return _whole_number(limit[0]) if len(limit) == 1 else None
    return _fetch_count(clauses["FETCH"]) if "FETCH" in clauses else None


def is_explain(sql: str, *, dialect: object = None) -> bool:
    """Whether the first word of the code of ``sql`` is EXPLAIN; False for text the check cannot read.

    Args:
        sql: The SQL query.
        dialect: The DatabaseType of the server, or its name, as in is_safe_query.
    """
    code = _code_of(sql, _dialect_of(dialect))
    return bool(code) and _is_word(code[0], "EXPLAIN")


def has_limit_word(sql: str, *, dialect: object = None) -> bool:
    """Whether the code of ``sql`` has the word LIMIT, FETCH or OFFSET at any depth.

    A word inside a literal, a quoted name or a comment does not count, nor one after a
    dot (``t.limit``). False for text the check cannot read.

    Args:
        sql: The SQL query.
        dialect: The DatabaseType of the server, or its name, as in is_safe_query.
    """
    code = _code_of(sql, _dialect_of(dialect)) or []
    return any(_is_keyword(code, index) and code[index].text.upper() in _LIMIT_WORDS for index in range(len(code)))


def apply_row_limit(sql: str, limit: int, *, dialect: object = None) -> str:
    """``sql`` with `` LIMIT {limit}`` appended, when can_append_limit says it can be.

    Otherwise ``sql`` is returned unchanged: a LIMIT that the query already has is kept,
    and so is any query the check is in doubt about. When the LIMIT is appended, trailing
    semicolons and comments are dropped. The limit is used as given: it is not lowered.

    Args:
        sql: The SQL query.
        limit: The number of rows of the LIMIT.
        dialect: The DatabaseType of the server, or its name, as in is_safe_query.

    Raises:
        TypeError: When ``limit`` is not a whole number.
    """
    if isinstance(limit, bool) or not isinstance(limit, numbers.Integral):
        raise TypeError(f"limit must be a whole number; got {limit!r} ({type(limit).__name__})")
    end = _limit_position(sql, dialect)
    if end is None:
        return sql
    return f"{sql[:end]} LIMIT {int(limit)}"


# What code_tokens gives: kind is word, number, symbol, string or identifier (a quoted name,
# whose text is without the quotes), and start and end are its place in the SQL
CodeToken = _Token


def code_tokens(sql: str, *, dialect: object = None) -> list[CodeToken] | None:
    """The tokens of ``sql`` without its comments; None for text the check cannot read.

    Args:
        sql: The SQL query.
        dialect: The DatabaseType of the server, or its name, as in is_safe_query.
    """
    try:
        tokens = _tokenize(sql, _dialect_of(dialect))
    except _UnreadableQueryError:
        return None
    return [token for token in tokens if token.kind != "comment"]
