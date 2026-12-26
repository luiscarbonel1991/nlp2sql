"""Correct SQL must not come back invalid when no semantic layer is configured.

Gold set from the rc15 field test: 14 realistic questions over the docker e-commerce
schema, each with a correct query checked with EXPLAIN. The fake OpenAI API returns that
exact query, so any is_valid=False comes from nlp2sql's own validation. rc15 marked 4 of
these 14 invalid (the heuristic plan's fact table was enforced as a business rule).
"""

import json
from pathlib import Path

import pytest
from fakes.fake_openai import FakeOpenAI

import nlp2sql
from nlp2sql import ProviderConfig

pytestmark = pytest.mark.integration

GOLD_QUESTIONS = json.loads((Path(__file__).parent / "data" / "gold_questions.json").read_text())


@pytest.mark.asyncio
async def test_correct_queries_are_valid_without_a_semantic_layer(postgres_available, fake_openai, isolated_caches):
    nlp = await nlp2sql.connect(
        postgres_available,
        provider=ProviderConfig(provider="openai", api_key="sk-test-not-a-real-key"),
    )

    invalid = {}
    for item in GOLD_QUESTIONS:
        fake_openai.sql = item["sql"]
        result = await nlp.ask(item["question"], execution_mode="generate_and_validate")
        if not result.is_valid:
            invalid[item["question"]] = result.metadata.get("execution_validation")

    assert invalid == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT status, COUNT(*) total FROM public.orders GROUP BY status",
        'SELECT u.region, SUM(o.total_amount) AS "Total Spent" FROM users u, orders o WHERE o.user_id = u.id '
        'GROUP BY u.region ORDER BY "Total Spent" DESC NULLS LAST',
    ],
    ids=["alias-without-as", "alias-of-two-words"],
)
async def test_a_correct_query_takes_one_model_call(
    sql: str, postgres_available: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    nlp = await nlp2sql.connect(
        postgres_available,
        provider=ProviderConfig(provider="openai", api_key="sk-test-not-a-real-key"),
    )
    fake_openai.sql = sql

    result = await nlp.ask("How much was sold?", validate=True, repair=True)

    assert result.is_valid
    assert result.rows
    assert fake_openai.calls("generate") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sql",
    [
        'SELECT first_name FROM users WHERE region <> "North Region"',
        'SELECT id FROM orders WHERE status NOT LIKE "%status%"',
        "SELECT id FROM orders # status_code of the order",
        "SELECT t.1er_nombre, SUM(2024_total) FROM (SELECT first_name AS 1er_nombre, id AS 2024_total FROM users) t "
        "WHERE 2024_total > 0 GROUP BY t.1er_nombre",
    ],
    ids=["value-in-double-quotes", "pattern-in-double-quotes", "comment", "names-that-start-with-a-digit"],
)
async def test_a_correct_mysql_query_takes_one_model_call(
    sql: str, mysql_available: str, fake_openai: FakeOpenAI, isolated_caches: Path
) -> None:
    nlp = await nlp2sql.connect(
        mysql_available,
        provider=ProviderConfig(provider="openai", api_key="sk-test-not-a-real-key"),
    )
    fake_openai.sql = sql

    result = await nlp.ask("Who buys here?", validate=True, repair=True)

    assert result.is_valid
    assert result.rows
    assert fake_openai.calls("generate") == 1
