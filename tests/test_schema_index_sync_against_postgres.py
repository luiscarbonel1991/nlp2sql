"""A table added and a table dropped between two connects, against the docker PostgreSQL (#163).

In 0.2.5 the second connect read the new table list and left the schema index as the first
one built it: each question embedded the added table in a call of its own, and the dropped
table stayed in the index. Here the schema of the test has three tables at the first
connect; one is added and one dropped before the second. The embeddings are a hashed bag of
words that counts its calls (tests/test_schema_index_sync.py), and the AI provider keeps the
prompt it is given, so no model is called. The schema and its tables are the test's own.
"""

import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg2
import pytest
from psycopg2 import sql
from test_schema_filters_index import CapturingProvider
from test_schema_index_sync import CountingEmbeddings, _assert_same_index

import nlp2sql
from nlp2sql.config.settings import settings
from nlp2sql.schema.embedding_manager import SchemaEmbeddingManager

pytestmark = pytest.mark.integration

QUESTION = "How many coupons were used in the orders of each store?"


def _run(url: str, statement: sql.Composable) -> None:
    conn = psycopg2.connect(url)
    conn.autocommit = True
    try:
        with conn.cursor() as cursor:
            cursor.execute(statement)
    finally:
        conn.close()


def _create_table(url: str, schema: str, table: str, columns: str) -> None:
    _run(url, sql.SQL("CREATE TABLE {}.{} (" + columns + ")").format(sql.Identifier(schema), sql.Identifier(table)))


@pytest.fixture
def shop_schema(postgres_available: str) -> Iterator[str]:
    """A schema of the test's own with three tables (testuser is the container's superuser)."""
    name = f"it163_{uuid.uuid4().hex[:8]}"
    _run(postgres_available, sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
    try:
        _create_table(postgres_available, name, "it163_stores", "id integer PRIMARY KEY, city text")
        _create_table(
            postgres_available,
            name,
            "it163_orders",
            f"id integer PRIMARY KEY, store_id integer REFERENCES {name}.it163_stores (id), total numeric",
        )
        _create_table(
            postgres_available,
            name,
            "it163_refunds",
            f"id integer PRIMARY KEY, order_id integer REFERENCES {name}.it163_orders (id), reason text",
        )
        yield name
    finally:
        _run(postgres_available, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


def _tables_of(index: SchemaEmbeddingManager) -> set[str]:
    return {info["element"].get("table_name") or info["element"]["name"] for info in index.id_to_schema.values()}


async def _connect(url: str, schema: str, embeddings: CountingEmbeddings) -> tuple[nlp2sql.NLP2SQL, CapturingProvider]:
    provider = CapturingProvider()
    nlp = await nlp2sql.connect(url, provider=provider, schema=schema, embedding_provider=embeddings)
    return nlp, provider


@pytest.mark.asyncio
async def test_the_next_connect_embeds_the_added_table_once_and_drops_the_dropped_one(
    postgres_available: str,
    shop_schema: str,
    isolated_caches: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _ = await _connect(postgres_available, shop_schema, CountingEmbeddings())
    assert _tables_of(first._service.schema_manager.embedding_manager) == {
        "it163_stores",
        "it163_orders",
        "it163_refunds",
    }

    _create_table(
        postgres_available, shop_schema, "it163_coupons", "id integer PRIMARY KEY, code text, discount numeric"
    )
    _run(postgres_available, sql.SQL("DROP TABLE {}.it163_refunds").format(sql.Identifier(shop_schema)))
    # The tables are read again at the next connect once the refresh interval has passed
    monkeypatch.setattr(settings, "schema_refresh_interval_hours", 0)

    embeddings = CountingEmbeddings()
    nlp, provider = await _connect(postgres_available, shop_schema, embeddings)

    # One call, with the texts of the added table: the table and its three columns
    [texts] = embeddings.calls
    assert len(texts) == 1 + 3
    assert all(re.search(r"\bit163_coupons\b", text) for text in texts)
    index = nlp._service.schema_manager.embedding_manager
    assert _tables_of(index) == {"it163_stores", "it163_orders", "it163_coupons"}

    # A question makes one call, with the question (and the words the search adds to it),
    # and embeds no table: 0.2.5 embedded it163_coupons in a call of its own each time
    embeddings.calls.clear()
    await nlp.ask(QUESTION)
    [[text]] = embeddings.calls
    assert text.startswith(QUESTION)
    sent = re.findall(r"^Table: (\S+)", provider.contexts[-1].schema_context, flags=re.MULTILINE)
    assert "it163_coupons" in {name.rsplit(".", 1)[-1] for name in sent}
    assert "it163_refunds" not in {name.rsplit(".", 1)[-1] for name in sent}

    # The index is the one a first connect builds with these tables
    monkeypatch.setenv("NLP2SQL_EMBEDDINGS_DIR", str(isolated_caches / "fresh"))
    fresh, _ = await _connect(postgres_available, shop_schema, CountingEmbeddings())
    _assert_same_index(index, fresh._service.schema_manager.embedding_manager)
