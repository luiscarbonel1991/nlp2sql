"""Stopwords and short words of a question do not count when found inside a column name (#159).

The column match of the relevance score counted every word of the question found inside a
column name. "Show me a list of all stores" found "a", "me", "of" and "all" inside nearly
every column, so on a large schema nearly every table scored as relevant and ten of them
took the place of the tables the question needs. Only words of three letters or more that
are not stopwords count now. A column whose whole name is in the question still counts
twice, and the scoring of table names does not change.
"""

import pytest
from test_schema_context_whole_schema import _manager, _table

from nlp2sql.core.entities import DatabaseType
from nlp2sql.schema.analyzer import SchemaAnalyzer
from nlp2sql.services.query_analysis_service import _STOP_WORDS
from nlp2sql.utils.stopwords import STOP_WORDS

LIST_STORES = "Show me a list of all stores"
# Names that hold "a", "me", "of", "all", "show" and "us" without being any of them
NOISY_COLUMNS = ["amount", "memo", "offset_days", "allowance", "showroom_code", "status"]


def _element(columns: list[str]) -> dict[str, object]:
    return {"name": "ledger", "type": "table", "columns": [{"name": name, "type": "text"} for name in columns]}


async def _score(scorer: str, question: str, columns: list[str]) -> float:
    analyzer = SchemaAnalyzer()
    element = _element(columns)
    if scorer == "single":
        return await analyzer.score_relevance(question, element, use_semantic=False)
    [(_, score)] = await analyzer.score_relevance_batch(question, [element], use_semantic=False)
    return score


SCORERS = ["single", "batch"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scorer", SCORERS)
async def test_stopwords_and_short_words_inside_column_names_do_not_count(scorer: str) -> None:
    # "us" is not a stopword, "show" and "all" are not short
    assert await _score(scorer, f"{LIST_STORES} near us", NOISY_COLUMNS) == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("scorer", SCORERS)
async def test_a_longer_word_inside_a_column_name_still_counts(scorer: str) -> None:
    # customer counts inside two columns; me, all, of and the count nowhere
    columns = ["customer_id", "customer_since", "memo", "allowance", "offset_days"]

    score = await _score(scorer, "Show me all of the customer rows", columns)

    assert score == pytest.approx(2 / 5 * 0.8)


@pytest.mark.asyncio
@pytest.mark.parametrize("scorer", SCORERS)
async def test_a_column_whose_whole_name_is_in_the_question_counts_twice(scorer: str) -> None:
    # ip is the whole name of a column: 2 of 4. Inside shipped_at and zipcode it no longer counts
    score = await _score(scorer, "Visits by ip", ["ip", "shipped_at", "zipcode", "notes"])

    assert score == pytest.approx(2 / 4 * 0.8)


@pytest.mark.asyncio
async def test_only_the_table_the_question_names_is_found_among_many() -> None:
    tables = [_table("stores", [("store_id", "integer"), ("city", "text")])]
    tables += [_table(f"t_{number:03d}", [(name, "text") for name in NOISY_COLUMNS]) for number in range(200)]
    manager = _manager(tables)

    found = await manager.find_relevant_tables(LIST_STORES, DatabaseType.POSTGRES)

    assert found == [("stores", 1.0)]


def test_the_stopwords_are_shared_with_the_question_analysis() -> None:
    """The schema package reads them from utils, not from services; the old name still works."""
    assert _STOP_WORDS is STOP_WORDS
    assert {"a", "all", "me", "of", "show"} <= STOP_WORDS
