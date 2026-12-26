"""Query validator that finds the columns a query names and the referenced tables do not have."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from ..core.entities import DatabaseType
from ..core.sql_keywords import SQL_KEYWORDS
from ..core.sql_safety import CodeToken, code_tokens
from ..ports.query_validator import QueryValidatorPort

# The words below are named with the place where they are no column. Many of them can also be
# one: PostgreSQL takes SELECT rows, filter FROM t, and MySQL takes SELECT only FROM t.

# Words of the language wherever they stand alone. No server takes one for a column without
# quotes, or it is in SQL_KEYWORDS and so never reported
_RESERVED = frozenset(
    {
        *("all", "and", "any", "as", "asc", "between", "binary", "both", "by", "case", "collate", "cross"),
        *("current_date", "current_time", "current_timestamp", "current_user", "default", "desc", "distinct"),
        *("else", "end", "except", "false", "fetch", "for", "from", "group", "having", "ilike", "in", "inner"),
        *("intersect", "into", "is", "join", "leading", "left", "like", "limit", "localtime", "localtimestamp"),
        *("natural", "not", "null", "offset", "on", "or", "order", "outer", "right", "select", "then", "to"),
        *("trailing", "true", "union", "using", "when", "where", "with"),
    }
)
# Those of them that are a value or end one, and those that can start one
_RESERVED_VALUES = frozenset(
    {
        *("asc", "current_date", "current_time", "current_timestamp", "current_user", "desc", "end", "false"),
        *("localtime", "localtimestamp", "null", "true"),
    }
)
_BEFORE_A_VALUE = _RESERVED_VALUES - {"asc", "desc", "end"} | {"all", "binary", "case", "distinct", "not"}
_ENDS_A_LIST = frozenset(
    {"except", "fetch", "for", "from", "group", "having", "intersect", "into", "limit", "offset"}
    | {"order", "union", "where"}
)

# After a value, also when no word or parenthesis comes next: a DIV -b, a SOUNDS LIKE b, NULL ERROR ON ERROR
_OPERATORS = frozenset(
    {"absent", "div", "error", "mod", "passing", "regexp", "rlike", "similar", "sounds", "value", "within", "xor"}
)
# After a value too, and the value is still over: INTERVAL 5 DAY, FETCH FIRST 5 ROWS ONLY
_ENDINGS = frozenset(
    {
        *("microsecond", "second", "minute", "hour", "day", "week", "month", "quarter", "year"),
        *("day_hour", "day_microsecond", "day_minute", "day_second", "hour_microsecond", "hour_minute"),
        *("hour_second", "minute_microsecond", "minute_second", "second_microsecond", "year_month"),
        *("sql_tsi_second", "sql_tsi_minute", "sql_tsi_hour", "sql_tsi_day", "sql_tsi_week", "sql_tsi_month"),
        *("sql_tsi_quarter", "sql_tsi_year", "isnull", "keys", "notnull", "only", "row"),
    }
)
_ENDING_PHRASES = frozenset(
    {
        *(("at", "local"), ("encoding", "utf8"), ("format", "json"), ("nulls", "first"), ("nulls", "last")),
        *(("preserve", "whitespace"), ("strip", "whitespace"), ("without", "unique")),
        *(("ignore", "nulls"), ("respect", "nulls")),
    }
)
# The frame of a window, and OFFSET 5 ROWS: no column comes after these in the same parentheses
_FRAMES = frozenset({"groups", "range", "rows"})
# Right after SELECT, in MySQL and MariaDB
_SELECT_MODIFIERS = frozenset(
    {
        *("distinctrow", "high_priority", "sql_big_result", "sql_buffer_result", "sql_cache"),
        *("sql_calc_found_rows", "sql_no_cache", "sql_small_result", "straight_join"),
    }
)
# The first word in the parentheses of these is not a column: EXTRACT(dow FROM x), XMLPARSE(CONTENT x)
_WORD_FIRST = frozenset({"extract", "get_format", "timestampadd", "timestampdiff", "xmlparse", "xmlserialize"})
# In the parentheses of these, a type comes after AS
_TYPE_LAST = frozenset({"cast", "try_cast", "weight_string", "xmlserialize"})
# Types that PostgreSQL takes before a string (TIME '10:00'), and the letters of B'01', E'\n', N'x', X'4D'
_LITERALS = frozenset({"b", "e", "n", "x"})
_TYPES = frozenset(
    {
        *("bit", "bool", "box", "bytea", "cidr", "circle", "date", "double", "inet", "interval", "json", "jsonb"),
        *("jsonpath", "line", "lseg", "macaddr", "money", "path", "point", "polygon", "real", "regclass", "text"),
        *("time", "timestamp", "timestamptz", "timetz", "tsquery", "tsvector", "uuid", "xml"),
    }
)
# MySQL and MariaDB take the name of a character set, with _ before it, before a string
_CHARACTER_SETS = frozenset(
    f"_{name}"
    for name in (
        *("armscii8", "ascii", "big5", "binary", "cp1250", "cp1251", "cp1256", "cp1257", "cp850", "cp852", "cp866"),
        *("cp932", "dec8", "eucjpms", "euckr", "gb18030", "gb2312", "gbk", "geostd8", "greek", "hebrew", "hp8"),
        *("keybcs2", "koi8r", "koi8u", "latin1", "latin2", "latin5", "latin7", "macce", "macroman", "sjis", "swe7"),
        *("tis620", "ucs2", "ujis", "utf16", "utf16le", "utf32", "utf8", "utf8mb3", "utf8mb4"),
    )
)
# Functions without parentheses
_POSTGRES_VALUES = frozenset(
    {"current_catalog", "current_role", "current_schema", "session_user", "system_user", "user"}
)
_MYSQL_VALUES = frozenset({"utc_date", "utc_time", "utc_timestamp"})
# Columns that every table of PostgreSQL has
_SYSTEM_COLUMNS = frozenset({"cmax", "cmin", "ctid", "tableoid", "xmax", "xmin"})
# Names this short are aliases far more often than columns
_SHORT = 2


def _is_close(name: str, column: str) -> bool:
    """Whether one is part of the other; "total amount" and total_amount are the same."""
    name, column = name.replace(" ", "_"), column.replace(" ", "_")
    return name in column or column in name


@dataclass
class _Clause:
    """Where the reader is inside one pair of parentheses or brackets, or in the outer query."""

    # The tokens between the two parentheses, and the word before them: CAST, OVER, AS
    tokens: range
    opener: str = ""
    in_select: bool = False
    # In the SELECT list, and in FROM
    in_list: bool = False
    in_from: bool = False
    expects_table: bool = False
    # In GROUP BY, HAVING or ORDER BY, where a name can be one that the list gives
    after_where: bool = False
    # In the COLUMNS of XMLTABLE, where each item starts with a new name
    defines_columns: bool = False
    # DISTINCT ON (...) is not a value, so what follows it is not an alias
    is_value: bool = True
    # What an alias after the parentheses stands for: see _NameReader._source
    source: str | None = None
    # The functions called in the item of the SELECT list being read
    calls: list[str] = field(default_factory=list)


class _Column(NamedTuple):
    qualifier: str | None
    name: str
    index: int
    after_where: bool


@dataclass
class _Alias:
    """Where the query gives a name to a value of a SELECT list; ``everywhere`` for any other name it defines."""

    index: int
    queries: set[range] = field(default_factory=set)
    everywhere: bool = False

    def is_seen_by(self, column: _Column) -> bool:
        """Whether ``column`` can use the name.

        The list itself cannot, up to the alias: the first amount of ``SUM(amount) amount``
        is a column. What comes later can (ORDER BY), and so can a query around this one.
        """
        return self.everywhere or self.index <= column.index or any(column.index not in query for query in self.queries)


@dataclass
class _Names:
    """The names of a query, in lower case, by what they stand for."""

    tables: set[str] = field(default_factory=set)
    # What the query names itself: aliases, CTEs, windows and the columns listed after one
    defined: dict[str, _Alias] = field(default_factory=dict)
    # Those that stand for the rows of a subquery, a function or a CTE
    queries: set[str] = field(default_factory=set)
    # The tables that an alias, or a table's own name, stands for
    sources: dict[str, set[str]] = field(default_factory=dict)
    # The functions of the SELECT items without an alias, with the queries that call them
    functions: dict[str, list[range]] = field(default_factory=dict)
    columns: list[_Column] = field(default_factory=list)

    def is_a_function(self, column: _Column) -> bool:
        """Whether ``column`` is named after a function, as PostgreSQL does.

        In ``SELECT t.lower FROM (SELECT lower(name) FROM users) t``, or in ORDER BY lower.
        """
        queries = self.functions.get(column.name, [])
        return bool(queries) and (column.after_where or any(column.index not in query for query in queries))


class _NameReader:
    """Reads the tokens of a query once and sorts its names. It does not know the schema.

    Two values never stand side by side, so the reader keeps track of whether a value has just
    ended. A name that comes then is an alias where the grammar takes one, or a word such as
    SEPARATOR; before that, it is a column unless it is a word named above in its place.
    """

    def __init__(self, sql: str, code: Sequence[CodeToken], *, is_mysql: bool, is_postgres: bool) -> None:
        self._code = code
        # Both are False when the database is not known
        self._is_mysql, self._is_postgres = is_mysql, is_postgres
        # In MySQL "..." is a string. With sql_mode ANSI_QUOTES it is a name, and before a dot it can only be one
        self._is_name = [
            token.kind == "word"
            or (
                token.kind == "identifier" and (not is_mysql or sql[token.start] != '"' or self._symbol(index + 1, "."))
            )
            for index, token in enumerate(code)
        ]
        # Where each "(" or "[" is closed; one that never is goes on to the end
        self._close: dict[int, int] = {}
        opened: list[int] = []
        for index in range(len(code)):
            if self._symbol(index, "(", "["):
                opened.append(index)
                self._close[index] = len(code)
            elif opened and self._symbol(index, ")", "]"):
                self._close[opened.pop()] = index
        self._names = _Names()
        self._clauses = [_Clause(range(len(code)))]
        self._after_value = False
        # After a table in FROM, its name; after a subquery, ""; None anywhere else
        self._source: str | None = None

    def read(self) -> _Names:
        index = 0
        while index < len(self._code):
            is_name = self._is_name[index] or self._must_be_a_name(index)
            index = self._read_name(index) if is_name else self._read_other(index)
        return self._names

    def _must_be_a_name(self, index: int) -> bool:
        """Whether the "..." at ``index`` is where MySQL takes no string: a table, its alias, a CTE or a window."""
        clause = self._clauses[-1]
        return self._code[index].kind == "identifier" and (
            clause.expects_table or self._source is not None or self._names_a_query(index)
        )

    def _is_string(self, index: int) -> bool:
        """Whether a string is at ``index``, "..." included where it is one."""
        in_code = 0 <= index < len(self._code)
        return in_code and self._code[index].kind in ("string", "identifier") and not self._is_name[index]

    def _can_be_a_literal(self, word: str, index: int) -> bool:
        """Whether the string at ``index`` can be of the type ``word``: in MySQL, DATE 'Order Date' cannot."""
        has_digits = any(char.isdigit() for char in self._code[index].text)
        return has_digits or word in _LITERALS or not self._is_mysql

    def _symbol(self, index: int, *symbols: str) -> bool:
        return 0 <= index < len(self._code) and self._code[index].kind == "symbol" and self._code[index].text in symbols

    def _word(self, index: int) -> str:
        """The word at ``index`` in lower case, or "" for anything else."""
        in_code = 0 <= index < len(self._code) and self._code[index].kind == "word"
        return self._code[index].text.lower() if in_code else ""

    def _touch(self, index: int) -> bool:
        """Whether nothing is between the token at ``index`` and the next one."""
        return 0 <= index < len(self._code) - 1 and self._code[index].end == self._code[index + 1].start

    def _starts_a_value(self, index: int) -> bool:
        if index >= len(self._code) or self._code[index].kind == "symbol":
            return self._symbol(index, "(", "@", ":", "$", "{")
        word = self._word(index)
        return word not in _RESERVED or word in _BEFORE_A_VALUE

    def _ends_an_item(self, index: int) -> bool:
        """Whether an item of a SELECT list is over at ``index``."""
        return index >= len(self._code) or self._symbol(index, ",", ")", ";") or self._word(index) in _ENDS_A_LIST

    def _name_end(self, index: int) -> int:
        """Where the name at ``index`` ends, a.b.c included."""
        end = index + 1
        while self._symbol(end, ".") and end + 1 < len(self._code):
            end += 2
        return end

    def _type_end(self, index: int) -> int:
        """Where the type at ``index`` ends: numeric(10, 2), character varying, timestamp with time zone, int[]."""
        end = self._name_end(index)
        while True:
            word = self._word(end)
            if self._symbol(end, "(", "["):
                end = self._close[end] + 1
            elif word in ("with", "without"):
                end += 3
            elif word in ("array", "precision", "varying"):
                end += 1
            else:
                return end

    def _read_other(self, index: int) -> int:
        """Read the symbol, number or string at ``index``."""
        clause = self._clauses[-1]
        after_value, source = self._after_value, self._source
        self._after_value, self._source = self._code[index].kind != "symbol", None
        if after_value and clause.in_list and self._is_string(index):
            # MySQL takes a string as an alias, also without AS: COUNT(*) 'Total Orders'
            return self._define(index, None)
        if self._symbol(index, "(", "["):
            # FROM (a JOIN b ...) or FROM (SELECT ...), which its first word tells apart
            inner = _Clause(range(index, self._close[index]), opener=self._word(index - 1))
            inner.in_from = inner.expects_table = clause.expects_table
            inner.after_where = clause.after_where
            inner.is_value = not (inner.opener == "on" and self._word(index - 2) == "distinct")
            inner.source = "" if clause.expects_table else source
            clause.expects_table = False
            self._clauses.append(inner)
        elif self._symbol(index, ")", "]") and len(self._clauses) > 1:
            closed = self._clauses.pop()
            self._after_value, self._source = closed.is_value, closed.source
        elif self._symbol(index, "}"):
            # {d '2025-01-01'} in MySQL
            self._after_value = True
        elif self._symbol(index, ","):
            clause.expects_table = clause.in_from
            clause.calls.clear()
        elif self._symbol(index, ":", "@"):
            return self._read_mark(index, after_value)
        return index + 1

    def _read_mark(self, index: int, after_value: bool) -> int:
        """Read the ``:`` or ``@`` at ``index``: a cast (x::text), a parameter (:day, @day) or an operator."""
        if self._symbol(index + 1, ":"):
            self._after_value = True
            return self._type_end(index + 2)
        # A value comes after the : of tags[1:5] and json_object('a' : b), and after the @> and <@ of PostgreSQL
        is_contained = self._symbol(index, "@") and self._symbol(index - 1, "<") and self._touch(index - 1)
        is_operator = after_value or self._symbol(index - 1, "[") or (is_contained and not self._is_mysql)
        if not is_operator and self._touch(index) and self._is_name[index + 1]:
            self._after_value = True
            return self._name_end(index + 1)
        return index + 1

    def _read_name(self, start: int) -> int:
        """Read the word or the name, a.b.c included, that starts at ``start``."""
        after = self._name_end(start)
        clause = self._clauses[-1]
        if after == start + 1:
            if self._word(start) == "operator" and self._symbol(after, "("):
                # a OPERATOR(pg_catalog.+) b
                self._after_value = False
                return self._close[after] + 1
            if self._word(start) in _RESERVED:
                return self._read_reserved(start)
            end = self._read_after_value(start) if self._after_value else self._read_before_a_value(start)
            if end is not None:
                return end
        self._after_value, self._source = True, None
        name = self._code[after - 1].text.lower()
        if clause.expects_table:
            clause.expects_table = False
            self._names.tables.add(name)
            self._names.sources.setdefault(name, set()).add(name)
            self._source = name
        elif self._names_a_query(after - 1):
            # FROM t WINDOW a AS (...), b AS (...): no table comes after the comma
            clause.in_from = False
            return self._define(start, None, is_query=True)
        elif self._symbol(after, "("):
            self._after_value = False
            if clause.in_list and not self._is_mysql:
                clause.calls.append(name)
                self._names.functions.setdefault(name, []).append(clause.tokens)
        elif not self._names_an_argument(after) and not self._continues_a_number(start):
            qualifier = self._code[after - 3].text.lower() if after > start + 1 else None
            self._names.columns.append(_Column(qualifier, name, start, clause.after_where))
        return after

    def _continues_a_number(self, index: int) -> bool:
        """Whether the word at ``index`` is the do_apellido of 2do_apellido, a name that MySQL allows."""
        return index > 0 and self._code[index - 1].kind == "number" and self._touch(index - 1)

    def _names_an_argument(self, after: int) -> bool:
        """Whether => or := is at ``after``: make_interval(days => 5)."""
        return (self._symbol(after, "=") and self._symbol(after + 1, ">")) or (
            self._symbol(after, ":") and self._symbol(after + 1, "=")
        )

    def _read_before_a_value(self, index: int) -> int | None:
        """Read the word at ``index`` where a value or a table can start; None when it can be a column or a table."""
        clause, is_listed = self._clauses[-1], self._symbol(index - 1, ",")
        if clause.expects_table:
            return self._read_before_a_table(index)
        if clause.defines_columns and is_listed:
            return self._define_typed(index)
        end = self._read_argument(index) if is_listed or self._symbol(index - 1, "(") else None
        if end is None:
            end = self._read_literal(index)
        return self._read_prefix(index) if end is None else end

    def _read_literal(self, index: int) -> int | None:
        """Read the word at ``index`` if it is a value, or a type or a character set before a string."""
        word = self._word(index)
        if (self._is_mysql and word in _MYSQL_VALUES) or (self._is_postgres and word in _POSTGRES_VALUES):
            self._after_value = True
            return index + 1
        if word in _CHARACTER_SETS and not self._is_postgres:
            return index + 1
        if (word in _TYPES and not self._is_mysql) or word in ("date", "time", "timestamp") or word in _LITERALS:
            end = self._type_end(index)
            # TIMESTAMP(3) '2025-01-01', but not TIMESTAMP(paid_at) 'Paid'
            is_call = any(self._is_name[i] for i in range(index + 2, self._close.get(index + 1, 0)))
            if self._is_string(end) and not is_call and self._can_be_a_literal(word, end):
                return end
        return None

    def _read_prefix(self, index: int) -> int | None:
        """Read the word at ``index`` if it is one that only stands before a value: SELECT SQL_NO_CACHE a."""
        word, before, after = self._word(index), self._word(index - 1), self._word(index + 1)
        if (word, after) in (("collation", "for"), ("grouping", "sets")) or (before, word) == ("limit", "rows"):
            # LIMIT ROWS EXAMINED 100 is of MariaDB
            return index + 2
        if word == "top" and index + 1 < len(self._code) and self._code[index + 1].kind == "number":
            return index + 2
        modifiers = frozenset() if self._is_postgres else _SELECT_MODIFIERS
        is_prefix = (
            (word == "interval" and not self._is_postgres)
            or (word in modifiers and before in modifiers | {"all", "distinct", "select"})
            or (word in ("asymmetric", "symmetric") and before == "between")
        )
        is_array = word == "array" and self._symbol(index + 1, "[")
        return index + 1 if is_array or (is_prefix and self._starts_a_value(index + 1)) else None

    def _read_before_a_table(self, index: int) -> int | None:
        word, clause = self._word(index), self._clauses[-1]
        if word == "values":
            clause.in_from = clause.expects_table = False
            return index + 1
        return index + 1 if word == "lateral" or (word == "only" and not self._is_mysql) else None

    def _read_argument(self, index: int) -> int | None:
        """Read the word at ``index`` when the function around it, and not a table, gives it its meaning."""
        word, clause, is_first = self._word(index), self._clauses[-1], self._symbol(index - 1, "(")
        opener, end = clause.opener, clause.tokens.stop
        if is_first and opener in ("as", "over") and word in _FRAMES:
            return end
        if (is_first and opener in _WORD_FIRST) or (not is_first and opener == "normalize"):
            return index + 1
        if is_first and opener in ("xmlelement", "xmlpi"):
            # XMLELEMENT(NAME client, ...)
            return index + 2
        if not is_first and opener == "xmlroot":
            # XMLROOT(x, VERSION y, STANDALONE YES)
            return index + 1 if word == "version" else end
        if not is_first and opener == "convert" and self._is_mysql:
            # CONVERT(x, UNSIGNED INTEGER)
            return end
        # VARIADIC is reserved in PostgreSQL, and a name like any other in MySQL
        return index + 1 if word == "variadic" and not self._is_mysql else None

    def _read_after_value(self, index: int) -> int | None:
        """Read the name at ``index``, where a value or a table has ended; None when it can only be a column."""
        word, after = self._word(index), self._word(index + 1)
        source, self._source = self._source, None
        end = self._read_after_table(index, source)
        if end is None:
            is_alias = self._clauses[-1].in_list and self._ends_an_item(index + 1)
            is_alias = is_alias and (word, after) != ("within", "group")
            end = self._define(index, None) if is_alias else self._read_ending(index)
        if end is None and (word in _OPERATORS or self._starts_a_value(index + 1)):
            self._after_value = False
            words = 3 if (word, after) in (("at", "time"), ("search", "breadth"), ("search", "depth")) else 1
            return index + words
        return end

    def _read_ending(self, index: int) -> int | None:
        """Read the word at ``index`` if it belongs to the value before it: INTERVAL 5 DAY, a DESC NULLS LAST."""
        word, after, end = self._word(index), self._word(index + 1), None
        if (word, after) in _ENDING_PHRASES:
            end = index + 2
        elif (word, after) == ("lock", "in"):
            # LOCK IN SHARE MODE
            end = index + 4
        elif word in _FRAMES:
            end = self._clauses[-1].tokens.stop
        elif word == "against":
            # MATCH (a) AGAINST ('x' IN NATURAL LANGUAGE MODE) takes no column
            end = self._close.get(index + 1, index) + 1
        elif word in _ENDINGS:
            end = index + 1
        elif word == "columns":
            end = self._read_columns(index + 1)
        elif word == "returning":
            end = self._type_end(index + 1)
        elif word == "set" and index + 1 < len(self._code):
            # SEARCH or CYCLE of a recursive CTE, which adds a column to it
            self._add_alias(self._code[index + 1].text.lower(), index + 1, everywhere=True)
            end = index + 2
        return end

    def _read_after_table(self, index: int, source: str | None) -> int | None:
        """Read the name at ``index`` in FROM: an alias, or a word such as USE INDEX."""
        word, after = self._word(index), self._word(index + 1)
        if word == "straight_join":
            self._after_value = False
            self._clauses[-1].expects_table = True
            return index + 1
        if (word in ("force", "ignore", "use") and after in ("index", "key")) or (
            word == "partition" and self._symbol(index + 1, "(")
        ):
            # The names of indexes or partitions
            self._source = source
            start = next((i for i in range(index + 1, index + 6) if self._symbol(i, "(")), index)
            return self._close.get(start, start) + 1
        if source is None or word == "lock":
            return None
        return self._define(index, source or None)

    def _read_columns(self, index: int) -> int:
        """Read what is after COLUMNS in JSON_TABLE or XMLTABLE: new names, their types and paths."""
        if not self._symbol(index, "("):
            self._clauses[-1].defines_columns = True
            return self._define_typed(index)
        close = self._close[index]
        for i in range(index + 1, close):
            starts_an_item = self._symbol(i - 1, ",") or self._word(i - 2) == "columns"
            if starts_an_item and self._word(i) != "nested":
                self._add_alias(self._code[i].text.lower(), i, everywhere=True)
        return close + 1

    def _define_typed(self, index: int) -> int:
        """Take the token at ``index`` as a new column, with its type after it."""
        if index < len(self._code):
            self._add_alias(self._code[index].text.lower(), index, everywhere=True)
        self._after_value = True
        return index + 3 if self._word(index + 1) == "for" else self._type_end(index + 1)

    def _read_reserved(self, index: int) -> int:
        """Read the reserved word at ``index``, with the words that belong to it."""
        word = self._word(index)
        after_value, source = self._after_value, self._source
        self._after_value, self._source = word in _RESERVED_VALUES, None
        if word == "as":
            return self._read_as(index, source)
        if word in ("collate", "using"):
            return self._read_named(index)
        if word == "is":
            return self._read_test(index + 1)
        if word == "with":
            return self._read_with(index, after_value, source)
        if word in _ENDS_A_LIST and (self._word(index - 1), word) != ("within", "group"):
            return self._read_clause(index)
        return self._read_connector(index, after_value)

    def _read_connector(self, index: int, after_value: bool) -> int:
        """Read SELECT, JOIN, ON, BY, NOT or any other reserved word at ``index`` that no method above reads."""
        word, clause = self._word(index), self._clauses[-1]
        if word == "select":
            clause.in_select = clause.in_list = True
            clause.in_from = clause.expects_table = clause.after_where = False
        elif word == "join":
            clause.expects_table = True
        elif word == "not" and after_value:
            # a NOT RLIKE b
            return index + 2
        elif word == "on" and not (clause.in_select or clause.in_from):
            # JSON_VALUE(a, '$.b' NULL ON EMPTY)
            self._after_value = True
            return index + 2
        elif word == "by" and clause.opener in ("xmlexists", "xmltable"):
            # PASSING BY REF x, or x BY VALUE
            self._after_value = after_value
            return index + 2
        return index + 1

    def _read_clause(self, index: int) -> int:
        """Read the word at ``index`` that starts a clause after the SELECT list."""
        word, clause, end = self._word(index), self._clauses[-1], index + 1
        if word == "from":
            return self._read_from(index)
        clause.in_list = clause.in_from = clause.expects_table = False
        if clause.in_select and word in ("group", "having", "order"):
            clause.after_where = True
        if word == "fetch":
            self._after_value = True
            return end + 1
        if word == "for" and clause.in_select:
            # FOR UPDATE OF a, b SKIP LOCKED
            self._after_value = True
            while end < len(self._code) and (self._symbol(end, ",") or self._is_name[end]):
                end += 1
        return end

    def _read_from(self, index: int) -> int:
        """Read the FROM at ``index``, which is not always the one before the tables."""
        clause, after = self._clauses[-1], self._word(index + 1)
        if self._word(index + 2) in ("ignore", "over", "respect") and after in ("first", "last"):
            # NTH_VALUE(x, 2) FROM FIRST OVER (...)
            self._after_value = True
            return index + 2
        # Not the FROM of EXTRACT(day FROM x) or IS DISTINCT FROM
        if self._word(index - 1) != "distinct" and (clause.in_select or len(self._clauses) == 1):
            clause.in_list = False
            clause.in_from = clause.expects_table = True
        return index + 1

    def _read_with(self, index: int, after_value: bool, source: str | None) -> int:
        """Read the WITH at ``index``: the start of a query, or the one of ORDINALITY, ROLLUP, TIES or UNIQUE."""
        if after_value:
            self._after_value, self._source = True, source
            return index + 2
        # FROM (WITH a AS (...) SELECT ...): the name of a CTE comes next, not a table
        self._clauses[-1].in_from = self._clauses[-1].expects_table = False
        return index + 2 if self._word(index + 1) == "recursive" else index + 1

    def _read_named(self, index: int) -> int:
        """Read COLLATE or USING at ``index`` with the collation, the character set or the new column it names."""
        name = index + 1
        if name >= len(self._code) or not self._is_name[name]:
            return name
        if self._word(index) == "using":
            # CYCLE id SET is_cycle USING path
            self._add_alias(self._code[name].text.lower(), name, everywhere=True)
        self._after_value = True
        return self._name_end(name)

    def _read_test(self, index: int) -> int:
        """Read what is after IS: only words, up to the FROM of IS DISTINCT FROM."""
        if self._word(index) == "not":
            index += 1
        if self._word(index) in ("nfc", "nfd", "nfkc", "nfkd"):
            index += 1
        is_json = self._word(index) == "json"
        index += 1
        while is_json and self._word(index) in (
            *("array", "keys", "object", "scalar", "unique", "value", "with", "without"),
        ):
            index += 1
        self._after_value = True
        return index

    def _read_as(self, index: int, source: str | None) -> int:
        """Read the AS at ``index`` with the alias or the type after it."""
        clause, after = self._clauses[-1], index + 1
        if clause.opener in _TYPE_LAST:
            self._after_value = True
            return clause.tokens.stop
        if self._symbol(after, "(") and source is not None:
            # FROM json_to_record(x) AS (name type, ...)
            self._after_value = True
            return self._define_listed(after)
        if after < len(self._code) and not self._starts_a_query(after):
            return self._define(after, source or None)
        return after

    def _starts_a_query(self, index: int) -> bool:
        """Whether the parentheses of a CTE or a window are at ``index``, with MATERIALIZED before them or not."""
        if self._word(index) == "not":
            index += 1
        return self._symbol(index + 1 if self._word(index) == "materialized" else index, "(")

    def _names_a_query(self, index: int) -> bool:
        """Whether ``name AS (`` or ``name (a, b) AS (`` is at ``index``: a CTE or a named window."""
        after = index + 1
        if self._symbol(after, "("):
            after = self._close[after] + 1
        return self._word(after) == "as" and self._starts_a_query(after + 1)

    def _define(self, index: int, table: str | None, *, is_query: bool = False) -> int:
        """Take the token at ``index`` as a name of the query's own, with the columns listed after it."""
        token, clause = self._code[index], self._clauses[-1]
        # MySQL takes a string as an alias: AS 'Total Spent'
        name = token.text.strip("'").lower()
        takes_columns = is_query or clause.in_from
        self._add_alias(name, index, everywhere=takes_columns)
        while clause.in_list and clause.calls:
            # lower(name) AS label is not named lower
            self._names.functions[clause.calls.pop()].remove(clause.tokens)
        if table is not None:
            self._names.sources.setdefault(name, set()).add(table)
        if takes_columns and (table is None or self._symbol(index + 1, "(")):
            self._names.queries.add(name)
        self._after_value = True
        return self._define_listed(index + 1)

    def _define_listed(self, index: int) -> int:
        """Take the names of the list at ``index``, if one starts there, as names of the query's own."""
        if not self._symbol(index, "("):
            return index
        for i in range(index + 1, self._close[index]):
            if self._symbol(i - 1, ",") or i == index + 1:
                self._add_alias(self._code[i].text.lower(), i, everywhere=self._clauses[-1].in_from)
        return self._close[index] + 1

    def _add_alias(self, name: str, index: int, *, everywhere: bool) -> None:
        alias = self._names.defined.setdefault(name, _Alias(index))
        alias.queries.add(self._clauses[-1].tokens)
        alias.everywhere = alias.everywhere or everywhere


class RegexQueryValidator(QueryValidatorPort):
    """Finds names in the position of a column that no referenced table has.

    A name is reported only when it is part of a real column's name, or the reverse
    (``amount`` for ``total_amount``): the query is not parsed in full, and such a name is
    very likely a mistake. Functions, types, schemas, tables and the names that the query
    defines itself, with AS or without it, are not columns.

    Args:
        database_type: The database the SQL is for. With MySQL, which stands for MariaDB
            too, ``"..."`` is a string and ``#`` starts a comment. A name in double quotes,
            which sql_mode ANSI_QUOTES allows, is then not reported when it is misspelt.
            Without MySQL, a query is read so only when it has names in backticks.
    """

    def __init__(self, database_type: DatabaseType | None = None) -> None:
        self._database_type = database_type

    async def validate_columns(self, sql: str, tables: list[Any]) -> list[str]:
        """Validate column names in SQL against the columns of referenced tables."""
        is_mysql = self._database_type == DatabaseType.MYSQL
        code = code_tokens(sql, dialect=self._database_type)
        if "`" in sql and (code is None or any(token.text == "`" for token in code)):
            # Names in backticks. A backtick in a string or a comment is only text
            is_mysql, code = True, code_tokens(sql, dialect=DatabaseType.MYSQL)
        if code is None:
            # The read-only check refuses text that cannot be read, and says why
            return []
        is_postgres = not is_mysql and self._database_type in (DatabaseType.POSTGRES, DatabaseType.REDSHIFT)
        names = _NameReader(sql, code, is_mysql=is_mysql, is_postgres=is_postgres).read()

        # One pass over the schema, which can have thousands of tables
        columns: dict[str, set[str]] = {}
        for table in tables:
            table_name = table.name.lower()
            if table_name in names.tables:
                columns.setdefault(table_name, set()).update(column["name"].lower() for column in table.columns)
        valid_columns = set().union(*columns.values())
        known = valid_columns | names.tables | SQL_KEYWORDS | (_SYSTEM_COLUMNS if is_postgres else frozenset())
        known_tables = set(columns)

        errors = {}
        for column in names.columns:
            name = column.name
            if len(name) <= _SHORT or name in known or self._may_come_from_elsewhere(column, names, known_tables):
                continue
            close = sorted(valid for valid in valid_columns if _is_close(name, valid))
            if close:
                errors[name] = (
                    f"Column '{name}' not found in tables ({', '.join(sorted(columns))}). "
                    f"Similar columns: {', '.join(close[:3])}"
                )

        return list(errors.values())

    @staticmethod
    def _may_come_from_elsewhere(column: _Column, names: _Names, known_tables: set[str]) -> bool:
        """Whether ``column`` can be a name the query defines, or a column of a table outside the schema."""
        sources = names.sources.get(column.qualifier, set()) if column.qualifier else set()
        if sources and not (sources | {column.qualifier}) & names.queries:
            # o.amount, where o is a table: an alias called amount is not one of its columns
            return not sources <= known_tables
        if names.is_a_function(column):
            return True
        alias = names.defined.get(column.name)
        if alias is None:
            return False
        # SUM(amount) amount: the first one can still be a column of a table outside the schema
        return alias.is_seen_by(column) or not names.tables <= known_tables | names.queries
