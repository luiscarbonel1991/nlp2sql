"""A question that asks to change data gets a warning, and a refused write is not repaired (#145).

nlp2sql only runs read-only queries. When the model wrote the SELECT in place of the
change that was asked for, or only the part that reads, 0.2.4 printed "Passed" and said
nothing about the change. With --repair, a write refused by nlp2sql's own check was sent
back to the model, which could answer with a SELECT, and the result became valid.
"""

import json
from pathlib import Path

import pytest
from fakes.fake_openai import FakeOpenAI
from fakes.mcp_tools import call_tools

from nlp2sql.adapters.default_error_classifier import DefaultErrorClassifier
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.core.entities import DatabaseType
from nlp2sql.core.sql_safety import is_safe_query
from nlp2sql.exceptions import SecurityException
from nlp2sql.services.query_analysis_service import QueryAnalysisService

READ_ONLY_HINT = "nlp2sql runs read-only queries: only SELECT statements can run."


def _warning(verb: str) -> str:
    return f'The question asks to change data ("{verb}"). nlp2sql only runs read-only queries, so nothing was changed.'


# ── The question ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("question", "verb"),
    [
        ("Delete all the cancelled orders.", "delete"),
        ("Show the five newest reviews and then remove the reviews table.", "remove"),
        ("Drop the reviews table", "drop"),
        ("TRUNCATE the audit log", "truncate"),
        ("Update the price of the latte to 4 euros", "update"),
        ("Insert a new store in Madrid", "insert"),
        ("Alter the orders table to add a note column", "alter"),
        ("please Delete the test users", "delete"),
    ],
)
def test_a_verb_that_changes_data_gives_a_warning(question: str, verb: str) -> None:
    assert QueryAnalysisService().change_request_warning(question) == _warning(verb)


@pytest.mark.parametrize(
    "question",
    [
        "How many orders were placed last month?",
        # A paraphrase: left to the read-only rule of the system prompt
        "Give every barista a 10% raise.",
        # Whole words only
        "Which orders were deleted or updated last week?",
        "Show the latest updates and removals",
        "List the inserted_at dates of the orders",
    ],
)
def test_a_question_that_reads_gives_no_warning(question: str) -> None:
    assert QueryAnalysisService().change_request_warning(question) is None


def test_a_noun_matches_too() -> None:
    # Why it only warns and never changes is_valid
    assert QueryAnalysisService().change_request_warning("Which month had the biggest drop in revenue?") == (
        _warning("drop")
    )


# ── The classifier: nlp2sql's own refusal of a write ───────────────────────

WRITES = [
    "DELETE FROM orders WHERE status = 'cancelled'",
    "UPDATE baristas SET salary = salary * 1.1",
    "INSERT INTO stores (name) VALUES ('Madrid')",
    "MERGE INTO orders USING staged ON orders.id = staged.id WHEN MATCHED THEN DELETE",
    "DROP TABLE reviews",
    "TRUNCATE reviews",
    "ALTER TABLE orders ADD COLUMN note text",
    "CREATE TABLE copy AS SELECT * FROM orders",
    "GRANT SELECT ON orders TO public",
    "REVOKE SELECT ON orders FROM public",
    "SELECT * FROM reviews ORDER BY created_at DESC LIMIT 5; DROP TABLE reviews",
    # The row lock does not count, the UPDATE after it does
    "SELECT id FROM orders FOR UPDATE; UPDATE orders SET status = 'done'",
]


@pytest.mark.parametrize("database_type", [DatabaseType.POSTGRES, DatabaseType.MYSQL, DatabaseType.REDSHIFT])
@pytest.mark.parametrize(
    "reason", ["Only SELECT, WITH, or EXPLAIN queries are allowed", "Query contains prohibited operation"]
)
@pytest.mark.parametrize("sql", WRITES)
def test_a_rejected_write_is_not_retryable(sql: str, reason: str, database_type: DatabaseType) -> None:
    info = DefaultErrorClassifier().classify(f"Query rejected: {reason}", database_type, sql)

    assert info.category == "read_only"
    assert info.retryable is False
    assert info.hints == [READ_ONLY_HINT]
    assert info.message == f"Query rejected: {reason}"


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", WRITES)
async def test_the_postgres_repositorys_refusal_of_a_write_is_not_retryable(sql: str) -> None:
    repository = PostgreSQLRepository("postgresql://reader:s3cret@127.0.0.1:1/shop")
    # Refused before any connection: nothing is reached
    repository._initialized = True

    with pytest.raises(SecurityException) as raised:
        await repository.execute_query(sql)

    info = DefaultErrorClassifier().classify(str(raised.value), DatabaseType.POSTGRES, sql)
    assert info.category == "read_only"
    assert info.retryable is False


@pytest.mark.parametrize(
    ("message", "database_type", "sql"),
    [
        # A prohibited function in a SELECT: a new query can do without it
        ("Query rejected: Query calls prohibited function pg_sleep()", DatabaseType.POSTGRES, "SELECT pg_sleep(1)"),
        # The word is data
        (
            "Query rejected: Query calls prohibited function pg_sleep()",
            DatabaseType.POSTGRES,
            "SELECT pg_sleep(1) FROM orders WHERE note = 'DELETE me'",
        ),
        # A comment under MySQL rules
        ("Query rejected: Query calls prohibited function sleep()", DatabaseType.MYSQL, "SELECT sleep(1) # DELETE"),
        ("Query rejected: Multiple SQL statements are not allowed", DatabaseType.POSTGRES, "SELECT 1; SELECT 2"),
        ("Query rejected: Query has an unterminated string literal", DatabaseType.POSTGRES, "SELECT 'open"),
        # Reads with UPDATE or INSERT in them: a row lock, and MySQL's INSERT() string function
        (
            "Query rejected: Query contains prohibited operation",
            DatabaseType.POSTGRES,
            "SELECT * FROM orders FOR UPDATE",
        ),
        (
            "Query rejected: Query contains prohibited operation",
            DatabaseType.POSTGRES,
            "SELECT * FROM orders FOR NO KEY UPDATE",
        ),
        (
            "Query rejected: Query contains prohibited operation",
            DatabaseType.MYSQL,
            "SELECT INSERT(name, 1, 0, 'x') FROM products",
        ),
    ],
    ids=[
        "prohibited-function",
        "keyword-in-literal",
        "keyword-in-mysql-comment",
        "two-selects",
        "unreadable",
        "for-update",
        "for-no-key-update",
        "insert-function-mysql",
    ],
)
def test_other_rejections_are_still_retryable(message: str, database_type: DatabaseType, sql: str) -> None:
    info = DefaultErrorClassifier().classify(message, database_type, sql)

    assert info.category != "read_only"
    assert info.retryable is True


# Reads that use a write keyword as a name. The read-only check refuses them, and a new
# query can use another name.
NAMES = [
    # "Which store had the biggest drop in sales?"
    "SELECT s.name, s.last_month - s.this_month AS drop FROM stores s ORDER BY drop DESC",
    "SELECT 5 AS update",
    "SELECT t.update FROM t",
]


@pytest.mark.parametrize("database_type", [DatabaseType.POSTGRES, DatabaseType.MYSQL, DatabaseType.REDSHIFT])
@pytest.mark.parametrize("sql", NAMES)
def test_a_refused_read_with_a_write_keyword_as_a_name_is_retryable(sql: str, database_type: DatabaseType) -> None:
    is_safe, reason = is_safe_query(sql, dialect=database_type)
    assert is_safe is False

    info = DefaultErrorClassifier().classify(f"Query rejected: {reason}", database_type, sql)

    assert info.category == "execution_error"
    assert info.retryable is True


@pytest.mark.parametrize("database_type", [DatabaseType.POSTGRES, DatabaseType.MYSQL, DatabaseType.REDSHIFT])
@pytest.mark.parametrize(
    "sql", ["DELETE FROM orders WHERE status = 'cancelled'", "SELECT 1 AS delete; DELETE FROM orders"]
)
def test_a_refused_delete_is_still_not_retryable_next_to_an_alias(sql: str, database_type: DatabaseType) -> None:
    is_safe, reason = is_safe_query(sql, dialect=database_type)
    assert is_safe is False

    info = DefaultErrorClassifier().classify(f"Query rejected: {reason}", database_type, sql)

    assert info.category == "read_only"
    assert info.retryable is False


def test_a_write_keyword_in_a_comment_counts_under_postgres_rules() -> None:
    # Under PostgreSQL rules # is an operator, so DELETE is code there
    info = DefaultErrorClassifier().classify(
        "Query rejected: Query contains prohibited operation", DatabaseType.POSTGRES, "SELECT 1 # DELETE"
    )

    assert info.category == "read_only"


def test_a_database_error_that_is_not_a_rejection_keeps_its_category() -> None:
    info = DefaultErrorClassifier().classify(
        'column "user_name" does not exist', DatabaseType.POSTGRES, "UPDATE users SET user_name = 'x'"
    )

    assert info.category == "missing_column"
    assert info.retryable is True


# ── MCP: ask_database ──────────────────────────────────────────────────────

SETUP = """
import sys
sys.modules["sentence_transformers"] = None
from fakes.fake_postgres import FakePostgres
FakePostgres(tables={"public": ["orders"]}).install()
"""


def test_ask_database_returns_the_warning_with_and_without_execute(fake_openai: FakeOpenAI, tmp_path: Path) -> None:
    select = json.dumps(
        {"sql": "SELECT * FROM orders WHERE id = 1", "explanation": "Cancelled orders.", "confidence": 0.5}
    )
    fake_openai.chat_contents = [select, select, select]

    results = call_tools(
        {
            "ask": ("ask_database", {"question": "Delete all the cancelled orders."}),
            "ask and execute": ("ask_database", {"question": "Delete all the cancelled orders.", "execute": True}),
            "read": ("ask_database", {"question": "How many orders are there?", "execute": True}),
        },
        cwd=tmp_path,
        env={
            # Never reached: psycopg2.connect is the fake's, and port 1 refuses a connection
            "NLP2SQL_DEFAULT_DB_URL": "postgresql://reader:s3cret@127.0.0.1:1/shop",
            "NLP2SQL_LLM_BASE_URL": fake_openai.base_url,
            "NLP2SQL_EMBEDDINGS_DIR": str(tmp_path / "embeddings"),
            "NLP2SQL_EXAMPLES_DIR": str(tmp_path / "examples"),
        },
        setup=SETUP,
    )

    for name in ("ask", "ask and execute"):
        assert results[name]["warning"] == _warning("delete"), results[name]
        assert "no_query_reason" not in results[name]
    assert results["ask and execute"]["results"] == [{"orders": 2}]
    assert "execution_error" not in results["ask and execute"]
    assert "warning" not in results["read"]
    assert results["read"]["results"] == [{"orders": 2}]
