"""Tables outside the schema filters never reach the model, against the docker PostgreSQL (#162).

0.2.4 reused a schema index built without filters for a run with ``include_tables``: the
embedding hits of the excluded tables were read with get_table_info() and sent. Here an
index of every table of testdb is built first, then a client that keeps orders and
order_items is asked about reviews, users and products. The embeddings count a few words
(tests/test_schema_filters_index.py), so no model is called; the AI provider keeps the
prompt it is given. Nothing is written to the database.
"""

import re
from pathlib import Path
from typing import Any

import pytest
from test_schema_filters_index import CapturingProvider, WordEmbeddings

import nlp2sql
from nlp2sql.adapters.openai_adapter import OpenAIAdapter
from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.utils.storage import index_directory_name

pytestmark = pytest.mark.integration

KEPT = ["orders", "order_items"]
FILTERS = {"include_tables": KEPT}
QUESTION = "How many reviews did each user write about products?"
EXCLUDED = ["reviews", "users", "products"]


class WordsOfTestdb(WordEmbeddings):
    VOCABULARY = ("review", "user", "product", "order", "item", "store", "channel", "rating")


@pytest.fixture
def loaded(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The tables read one by one with PostgreSQLRepository.get_table_info()."""
    names: list[str] = []
    original = PostgreSQLRepository.get_table_info

    async def recording(self: PostgreSQLRepository, table_name: str, schema_name: str | None = None) -> Any:  # noqa: ANN401
        names.append(table_name)
        return await original(self, table_name, schema_name)

    monkeypatch.setattr(PostgreSQLRepository, "get_table_info", recording)
    return names


async def _connect(url: str, schema_filters: dict[str, Any] | None) -> tuple[nlp2sql.NLP2SQL, CapturingProvider]:
    provider = CapturingProvider()
    nlp = await nlp2sql.connect(
        url, provider=provider, embedding_provider=WordsOfTestdb(), schema_filters=schema_filters
    )
    return nlp, provider


@pytest.mark.asyncio
async def test_an_index_of_every_table_does_not_send_the_excluded_ones(
    postgres_available: str, isolated_caches: Path, loaded: list[str]
) -> None:
    everything, _ = await _connect(postgres_available, None)
    relevant = await everything._service.schema_manager.find_relevant_tables(QUESTION, everything._database_type)
    # Without filters the question finds the tables it names
    assert set(EXCLUDED) <= {name for name, _ in relevant}

    nlp, provider = await _connect(postgres_available, FILTERS)
    result = await nlp.ask(QUESTION)

    context = provider.contexts[-1]
    prompt = OpenAIAdapter(api_key="test-key")._build_prompt(context)
    assert sorted(re.findall(r"^Table: (\S+)", context.schema_context, flags=re.MULTILINE)) == sorted(KEPT)
    plan_lines = [line for line in prompt.splitlines() if line.startswith(("- Fact table:", "- Supporting tables:"))]
    assert plan_lines
    assert not [name for name in EXCLUDED for line in plan_lines if re.search(rf"\b{name}\b", line)]
    assert set(result.metadata["relevant_tables"]) <= set(KEPT)
    assert loaded == []
    # The filters have an index of their own, next to the one without them
    embeddings = isolated_caches / "embeddings"
    assert (embeddings / index_directory_name(postgres_available, "public") / "schema_index.faiss").is_file()
    filtered = nlp._service.schema_manager.embedding_manager
    assert filtered.index_path == embeddings / index_directory_name(postgres_available, "public", FILTERS)
    assert {
        element["element"].get("table_name") or element["element"]["name"] for element in filtered.id_to_schema.values()
    } == set(KEPT)
