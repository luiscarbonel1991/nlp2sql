"""Default execution error classifier."""

from __future__ import annotations

import re

from ..core.entities import DatabaseType, ExecutionErrorInfo
from ..core.sql_safety import has_write_keyword
from ..core.statement_timeout import names_the_limit, says_not_answered
from ..ports.error_classifier import ErrorClassifierPort

# PyMySQL writes an error as "(1054, \"Unknown column ...\")". The number says what failed;
# the words do not: a syntax error quotes the query, which can hold "column" or "table",
# and "FUNCTION db.f does not exist" reads like a missing column.
_MYSQL_ERROR_CODE = re.compile(r"\((\d{4}),")

_MYSQL_SYNTAX_HINTS = [
    "Regenerate using syntax supported by MySQL and MariaDB.",
    "Avoid PostgreSQL idioms: :: casts, ILIKE, || concatenation, DATE_TRUNC, STRING_AGG, FULL OUTER JOIN, "
    "DISTINCT ON, NULLS LAST and INTERVAL '1 month'.",
]

# Sent with a timeout. The query service does not run again the SQL that timed out, and
# repairs a question's timeouts once
_TIMEOUT_HINTS = [
    "Prefer simpler aggregations, fewer joins, and explicit limits.",
    "Write a query that reads less: the same SQL will not be run again.",
]

# How a timeout reads without a MySQL error number or a repository's words for it:
# PostgreSQL's "canceling statement due to statement timeout", and the texts of MySQL and
# MariaDB
_TIMEOUT_TEXTS = (
    "timeout",
    "maximum statement execution time exceeded",
    "max_statement_time exceeded",
)

# What PyMySQL says when its read_timeout passes, without and with TLS
_NOT_ANSWERED_TEXTS = ("during query (timed out)", "during query (the read operation timed out)")

# code -> (category, retryable, hints)
_MYSQL_ERRORS: dict[int, tuple[str, bool, list[str]]] = {
    1054: (
        "missing_column",
        True,
        ["Verify exact column names from the schema.", "Avoid inferring columns not present in the schema."],
    ),
    1146: (
        "missing_table",
        True,
        ["Use only tables present in the retrieved schema context.", "Check schema prefixes if needed."],
    ),
    1064: ("function_not_supported", True, _MYSQL_SYNTAX_HINTS),
    1305: ("function_not_supported", True, _MYSQL_SYNTAX_HINTS),
    1055: (
        "execution_error",
        True,
        ["Add every selected column that is not inside an aggregate function to GROUP BY."],
    ),
    3024: ("timeout", True, _TIMEOUT_HINTS),  # MySQL's max_execution_time
    1969: ("timeout", True, _TIMEOUT_HINTS),  # MariaDB's max_statement_time
    1044: ("permission", False, ["The database user cannot read this database."]),
    1045: ("permission", False, ["The database user or its password was refused."]),
    1142: ("permission", False, ["The database user cannot read this table."]),
    1143: ("permission", False, ["The database user cannot read this column."]),
    1792: ("read_only", False, ["nlp2sql runs read-only queries: only SELECT statements can run."]),
}


class DefaultErrorClassifier(ErrorClassifierPort):
    """Classify common SQL execution errors into repair-friendly buckets."""

    def classify(
        self,
        error_message: str,
        database_type: DatabaseType,
        sql: str,
    ) -> ExecutionErrorInfo:
        lowered = error_message.lower()

        known = self._known_error(error_message, database_type, sql)
        if known is not None:
            return known

        # Before the words below: "cannot execute CREATE TABLE in a read-only transaction"
        # names a table, and asking the model again cannot make a write allowed
        if "read-only transaction" in lowered or "read only transaction" in lowered:
            return ExecutionErrorInfo(
                category="read_only",
                message=error_message,
                retryable=False,
                hints=["nlp2sql runs read-only queries: only SELECT statements can run."],
            )

        if any(token in lowered for token in ("column", "does not exist", "unknown column")):
            return ExecutionErrorInfo(
                category="missing_column",
                message=error_message,
                retryable=True,
                hints=[
                    "Verify exact column names from the schema.",
                    "Avoid inferring columns not present in the schema.",
                ],
            )
        if any(token in lowered for token in ("relation", "table", "view", "not found")):
            return ExecutionErrorInfo(
                category="missing_table",
                message=error_message,
                retryable=True,
                hints=["Use only tables present in the retrieved schema context.", "Check schema prefixes if needed."],
            )
        if any(token in lowered for token in ("function", "not supported", "syntax error", "parse error")):
            hints = ["Regenerate using syntax supported by the target database."]
            if database_type == DatabaseType.REDSHIFT:
                hints.append(
                    "For Redshift avoid INTERVAL arithmetic, TRUNC(date, format), DISTINCT ON, and STRING_AGG."
                )
            return ExecutionErrorInfo(
                category="function_not_supported",
                message=error_message,
                retryable=True,
                hints=hints,
            )
        if any(token in lowered for token in ("permission", "access denied", "not authorized")):
            return ExecutionErrorInfo(
                category="permission",
                message=error_message,
                retryable=False,
                hints=[
                    "Choose accessible tables and columns only when the schema/context indicates they are available."
                ],
            )
        if any(text in lowered for text in _NOT_ANSWERED_TEXTS):
            return self._not_answered(error_message)
        # Checked last: an error that quotes the query, such as `column "timeout" does not
        # exist`, can hold these words. The server's text of a timeout, without a repository's
        # words before it, holds none of the words above unless it has a CONTEXT line
        if any(text in lowered for text in _TIMEOUT_TEXTS):
            return self._timeout(error_message)

        return ExecutionErrorInfo(
            category="execution_error",
            message=error_message,
            retryable=True,
            hints=["Regenerate the SQL with a simpler query shape and stricter adherence to the schema context."],
            metadata={"sql_preview": sql[:120]},
        )

    @classmethod
    def _known_error(cls, error_message: str, database_type: DatabaseType, sql: str) -> ExecutionErrorInfo | None:
        """An error that the words below must not decide, or None.

        A write that nlp2sql refused, a MySQL error by its number, and a query that the limit
        stopped or that got no answer, by a repository's own words for it: the server's words
        that follow them can hold "function", "column" or a quoted statement.
        """
        if says_not_answered(error_message):
            return cls._not_answered(error_message)
        known = cls._refused_write(error_message, database_type, sql)
        if known is None and database_type == DatabaseType.MYSQL:
            known = cls._classify_mysql(error_message)
        if known is None and names_the_limit(error_message):
            known = cls._timeout(error_message)
        return known

    @staticmethod
    def _timeout(error_message: str) -> ExecutionErrorInfo:
        return ExecutionErrorInfo(
            category="timeout",
            message=error_message,
            retryable=True,
            hints=list(_TIMEOUT_HINTS),
        )

    @staticmethod
    def _not_answered(error_message: str) -> ExecutionErrorInfo:
        """The server went silent. The SQL is not the cause, so another one would wait as long."""
        return ExecutionErrorInfo(
            category="server_not_answering",
            message=error_message,
            retryable=False,
            hints=["The database did not answer: check the server and the network, then ask again."],
        )

    @staticmethod
    def _refused_write(error_message: str, database_type: DatabaseType, sql: str) -> ExecutionErrorInfo | None:
        """nlp2sql's own read-only check refused a query with a write keyword, or None.

        execute_query raises "Query rejected: ..." before the query reaches the database.
        Asking the model again cannot make a write allowed, and a SELECT in its place would
        pass. has_write_keyword says which queries count. Other rejections, such as a
        prohibited function in a SELECT, stay retryable.
        """
        if not error_message.startswith("Query rejected:") or not has_write_keyword(sql, dialect=database_type):
            return None
        return ExecutionErrorInfo(
            category="read_only",
            message=error_message,
            retryable=False,
            hints=["nlp2sql runs read-only queries: only SELECT statements can run."],
        )

    @staticmethod
    def _classify_mysql(error_message: str) -> ExecutionErrorInfo | None:
        """Classify by the error number of MySQL and MariaDB, when the message carries one."""
        match = _MYSQL_ERROR_CODE.search(error_message)
        if match is None:
            return None
        code = int(match.group(1))
        known = _MYSQL_ERRORS.get(code)
        if known is None:
            return None
        category, retryable, hints = known
        return ExecutionErrorInfo(
            category=category,
            message=error_message,
            retryable=retryable,
            hints=list(hints),
            metadata={"mysql_error_code": code},
        )
