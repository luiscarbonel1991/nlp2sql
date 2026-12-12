"""`nlp2sql query` against MySQL and MariaDB: the max_tokens and temperature it asks with (#125).

`query` sent max_tokens 1000 whatever NLP2SQL_MAX_TOKENS said. The same checks run against
PostgreSQL in `test_cli_against_postgres.py`; the cases are in `test_cli_generation_parameters.py`.
"""

from collections.abc import Iterator

import pytest
from fakes.fake_gemini import FakeGemini
from fakes.fake_openai import FakeOpenAI
from test_cli_generation_parameters import CASES, SetEnvironment, check_endpoint_request, check_gemini_request

pytest.importorskip("pymysql")

pytestmark = pytest.mark.integration


@pytest.fixture
def endpoint() -> Iterator[FakeOpenAI]:
    """An OpenAI-compatible server that serves an open model."""
    fake = FakeOpenAI().start()
    yield fake
    fake.stop()


@pytest.mark.parametrize("case", CASES)
def test_query_asks_gemini_for_the_budget_of_the_options_or_the_variables(
    mysql_available: str, fake_gemini: FakeGemini, generation_environment: SetEnvironment, case: str
) -> None:
    """2000 without options, NLP2SQL_MAX_TOKENS when it is set, and --max-tokens over both."""
    check_gemini_request(mysql_available, fake_gemini, generation_environment, case)


@pytest.mark.parametrize("case", CASES)
def test_query_asks_an_endpoint_with_the_options_or_the_variables(
    mysql_available: str, endpoint: FakeOpenAI, generation_environment: SetEnvironment, case: str
) -> None:
    """max_tokens and temperature as for Gemini, with NLP2SQL_TEMPERATURE and --temperature."""
    check_endpoint_request(mysql_available, endpoint, generation_environment, case)
