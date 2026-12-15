"""A real statement timeout on MySQL 8.4 and MariaDB 11.4 (issue #161).

The checks of tests/test_repair_after_timeout_against_postgres.py, on each MySQL server, and
the server's own text is classified as a timeout also without its error number. sleep() is
refused by the read-only check, so the slow queries are cross joins of information_schema.
"""

import pytest
from fakes.fake_openai import FakeOpenAI
from test_repair_after_timeout_against_postgres import (
    check_timeout_error,
    different_slow_query_gets_one_repair,
    same_slow_query_is_not_run_again,
)

from nlp2sql.adapters.default_error_classifier import DefaultErrorClassifier
from nlp2sql.core.entities import DatabaseType
from nlp2sql.exceptions import SchemaException

pymysql = pytest.importorskip("pymysql")

from nlp2sql.adapters.mysql_repository import MySQLRepository  # noqa: E402 - after the driver check

pytestmark = pytest.mark.integration

# Far more rows than either server can count in a second
MYSQL_SLOW = (
    "SELECT COUNT(*) FROM information_schema.COLUMNS a, information_schema.COLUMNS b, information_schema.COLUMNS c"
)
MYSQL_OTHER_SLOW = f"{MYSQL_SLOW}, information_schema.COLUMNS d"

SERVER_TEXTS = {
    "mysql": (3024, "Query execution was interrupted, maximum statement execution time exceeded"),
    "mariadb": (1969, "Query execution was interrupted (max_statement_time exceeded)"),
}


@pytest.mark.asyncio
async def test_the_timeout_names_the_limit(mysql_available: str) -> None:
    with pytest.raises(SchemaException) as error:
        await MySQLRepository(mysql_available).execute_query(MYSQL_SLOW, timeout_seconds=1)

    check_timeout_error(error.value, DatabaseType.MYSQL)
    code, server_text = error.value.__cause__.args
    assert (code, server_text) == SERVER_TEXTS[mysql_available.split(":", 1)[0]]
    # The text alone, without the error number, also read as another database's
    for database_type in (DatabaseType.MYSQL, DatabaseType.POSTGRES):
        assert DefaultErrorClassifier().classify(server_text, database_type, "").category == "timeout"


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_caches")
async def test_repair_does_not_run_the_same_slow_query_again(mysql_available: str, fake_openai: FakeOpenAI) -> None:
    await same_slow_query_is_not_run_again(mysql_available, MYSQL_SLOW, fake_openai)


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_caches")
async def test_a_different_slow_query_gets_one_repair(mysql_available: str, fake_openai: FakeOpenAI) -> None:
    await different_slow_query_gets_one_repair(mysql_available, MYSQL_SLOW, MYSQL_OTHER_SLOW, fake_openai)
