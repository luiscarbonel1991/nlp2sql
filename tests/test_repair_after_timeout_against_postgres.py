"""A real statement timeout on PostgreSQL (issue #161).

The server cancels a query at a 1 s limit. The error names the limit and is classified as a
timeout, and with repair on, the SQL that timed out is not run again and a different slow
query gets one repair. The provider is the local fake OpenAI API, so no model is called.
pg_sleep() is refused by the read-only check, so the slow queries are cross joins.
tests/test_repair_after_timeout_against_mysql.py does the same on MySQL and MariaDB.
"""

import json
from typing import Any

import pytest
from fakes.fake_openai import FakeOpenAI

import nlp2sql
from nlp2sql import ProviderConfig
from nlp2sql.adapters.default_error_classifier import DefaultErrorClassifier
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.client import NLP2SQL
from nlp2sql.core.entities import DatabaseType
from nlp2sql.core.statement_timeout import HOW_TO_CHANGE_THE_LIMIT
from nlp2sql.exceptions import SchemaException

pytestmark = pytest.mark.integration

# Far more rows than the server can count in a second
POSTGRES_SLOW = "SELECT COUNT(*) FROM generate_series(1, 100000) AS a, generate_series(1, 100000) AS b"
POSTGRES_OTHER_SLOW = "SELECT COUNT(*) FROM generate_series(1, 200000) AS a, generate_series(1, 100000) AS b"
# Slow, and spends most of its time in the SQL functions behind information_schema's columns
POSTGRES_SLOW_IN_FUNCTIONS = (
    "SELECT COUNT(a.character_maximum_length) FROM information_schema.columns AS a, "
    "information_schema.columns AS b, information_schema.columns AS c"
)

QUESTION = "How many pairs of rows are there?"
LIMIT_TEXT = "Query execution failed: cancelled after 1 s (statement timeout): "


def _answer(sql: str) -> str:
    return json.dumps({"sql": sql, "explanation": "", "confidence": 0.9})


async def _connect_counting(url: str) -> tuple[NLP2SQL, list[str]]:
    """connect() with the fake OpenAI API, and the list of the SQL that each execution ran."""
    nlp = await nlp2sql.connect(url, provider=ProviderConfig(provider="openai", api_key="sk-test"))
    port = nlp._service.execution_port
    run = port.execute_readonly
    executed: list[str] = []

    async def execute_readonly(sql: str, timeout_seconds: int = 30) -> dict[str, Any]:
        executed.append(sql)
        return await run(sql, timeout_seconds=timeout_seconds)

    port.execute_readonly = execute_readonly
    return nlp, executed


def check_timeout_error(error: SchemaException, database_type: DatabaseType) -> None:
    """The error of a query cancelled at a 1 s limit: it names the limit and is a timeout."""
    message = str(error)
    assert message.startswith(LIMIT_TEXT), message
    assert message.endswith(HOW_TO_CHANGE_THE_LIMIT)
    assert DefaultErrorClassifier().classify(message, database_type, "").category == "timeout"


async def same_slow_query_is_not_run_again(url: str, slow: str, fake_openai: FakeOpenAI) -> None:
    """A stand-in provider answers ``slow`` to every request, as in #161: it runs once."""
    fake_openai.sql = slow
    nlp, executed = await _connect_counting(url)

    result = await nlp.ask(QUESTION, repair=True, timeout_seconds=1)

    # Before: run 1 + NLP2SQL_RETRY_ATTEMPTS (3) times, with three repairs
    assert executed == [slow]
    assert fake_openai.calls("generate") == 2  # noqa: PLR2004 - the question and one repair
    assert result.is_valid is False
    execution = result.metadata["execution_validation"]
    assert execution["decision"] == "same_sql_as_timeout"
    assert execution["error"].startswith(LIMIT_TEXT)
    assert execution["error"].endswith("The repaired SQL is the same, so it was not run again.")


async def different_slow_query_gets_one_repair(url: str, slow: str, other_slow: str, fake_openai: FakeOpenAI) -> None:
    """The repair of ``slow`` is ``other_slow``, which times out too: no second repair."""
    fake_openai.chat_contents = [_answer(slow), _answer(other_slow)]
    fake_openai.sql = "SELECT 1"
    nlp, executed = await _connect_counting(url)

    result = await nlp.ask(QUESTION, repair=True, timeout_seconds=1)

    assert executed == [slow, other_slow]
    assert fake_openai.calls("generate") == 2  # noqa: PLR2004
    assert result.sql == other_slow
    execution = result.metadata["execution_validation"]
    assert execution["decision"] == "timeout_repair_limit_reached"
    assert execution["error"].startswith(LIMIT_TEXT)
    assert [attempt["error_category"] for attempt in result.metadata["repair_attempts"]] == ["timeout"]


@pytest.mark.asyncio
async def test_the_timeout_names_the_limit(postgres_available: str) -> None:
    with pytest.raises(SchemaException) as error:
        await PostgreSQLRepository(postgres_available).execute_query(POSTGRES_SLOW, timeout_seconds=1)

    check_timeout_error(error.value, DatabaseType.POSTGRES)
    server_text = str(error.value.__cause__)
    assert server_text.strip() == "canceling statement due to statement timeout"
    assert DefaultErrorClassifier().classify(server_text, DatabaseType.POSTGRES, "").category == "timeout"


@pytest.mark.asyncio
async def test_a_timeout_inside_a_function_is_a_timeout(postgres_available: str) -> None:
    # The columns of information_schema.columns call SQL functions: most cancels land in one
    # of them, and the error then has a line like `CONTEXT:  SQL function "_pg_truetypmod"
    # statement 1`. Before, "function" made it function_not_supported, so repair ran it again
    repository = PostgreSQLRepository(postgres_available)
    # About three cancels in four land in a function: run it until one does
    for _ in range(6):
        with pytest.raises(SchemaException) as error:
            await repository.execute_query(POSTGRES_SLOW_IN_FUNCTIONS, timeout_seconds=1)
        assert str(error.value).startswith(LIMIT_TEXT)
        assert DefaultErrorClassifier().classify(str(error.value), DatabaseType.POSTGRES, "").category == "timeout"
        if "CONTEXT:  SQL function" in str(error.value):
            break
    else:
        pytest.fail("no cancel landed in a function: the test did not check what it is for")


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_caches")
async def test_repair_does_not_run_the_same_slow_query_again(postgres_available: str, fake_openai: FakeOpenAI) -> None:
    await same_slow_query_is_not_run_again(postgres_available, POSTGRES_SLOW, fake_openai)


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_caches")
async def test_a_different_slow_query_gets_one_repair(postgres_available: str, fake_openai: FakeOpenAI) -> None:
    await different_slow_query_gets_one_repair(postgres_available, POSTGRES_SLOW, POSTGRES_OTHER_SLOW, fake_openai)
