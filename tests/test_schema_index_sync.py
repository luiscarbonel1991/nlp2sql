"""The schema index follows the table list (#163).

Once a schema index was on disk, initialize() never compared it with the tables: a table
added later was never indexed, and each question embedded each such table in its own call
to the embedding provider. In an offline test of 0.2.5, 200 tables added to a database of
500 cost 201 encode calls per question (201 paid requests with OpenAI embeddings), and the
tables dropped stayed in the index. Now every start, and refresh_schema(), rebuilds the
index the manager owns in the order of the table list, reusing the stored vectors: only new
or changed texts are embedded, in one call, and questions never embed tables.

The embeddings here are a hashed bag of words, the same in every process, that count their
calls; no provider is called.
"""

import asyncio
import hashlib
import json
import logging
import os
import pickle
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import faiss
import numpy as np
import pytest
from click.testing import CliRunner
from sklearn.feature_extraction.text import TfidfVectorizer

from nlp2sql.cli import cli
from nlp2sql.core.entities import DatabaseType
from nlp2sql.exceptions import SchemaException
from nlp2sql.ports.embedding_provider import EmbeddingProviderPort
from nlp2sql.ports.schema_repository import SchemaMetadata, SchemaRepositoryPort, TableInfo
from nlp2sql.schema import embedding_manager
from nlp2sql.schema.embedding_manager import SchemaEmbeddingManager
from nlp2sql.schema.manager import SchemaManager, record_tables_refresh, tables_refresh_due
from nlp2sql.utils.cache_files import read_json
from nlp2sql.utils.storage import index_directory_name

PG = DatabaseType.POSTGRES
URL = "postgresql://analyst:s3cret@db.example.com:5432/cafe"
TOPICS = ("sales", "stock", "staff", "loyalty", "payment", "supplier", "shipment", "invoice", "refund", "campaign")
QUESTIONS = (
    "Which supplier has the most open invoices?",
    "Total refund amount by campaign",
    "How many loyalty members joined this month?",
)
INDEX_FILES = ("schema_index.faiss", "schema_metadata.json")


# ── Doubles ───────────────────────────────────────────────────────────────


class CountingEmbeddings(EmbeddingProviderPort):
    """A hashed bag of words: texts that share words are near. Keeps the texts of each call."""

    DIMENSION = 32

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    @property
    def provider_type(self) -> str:
        return "counting"

    def get_embedding_dimension(self) -> int:
        return self.DIMENSION

    async def encode(self, texts: list[str]) -> np.ndarray:
        self.calls.append(list(texts))
        vectors = np.zeros((len(texts), self.DIMENSION), dtype=np.float32)
        for row, text in enumerate(texts):
            for word in re.findall(r"[a-z]+", text.lower()):
                seed = int.from_bytes(hashlib.sha256(word.encode()).digest()[:8], "little")
                vectors[row] += np.random.default_rng(seed).standard_normal(self.DIMENSION).astype(np.float32)
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        return vectors / np.where(norms == 0, 1, norms)


class FailingOnBatches(CountingEmbeddings):
    """Embeds a question; fails to embed schema elements, as a provider that is down for big requests."""

    async def encode(self, texts: list[str]) -> np.ndarray:
        if len(texts) > 1:
            self.calls.append(list(texts))
            raise RuntimeError("provider down")
        return await super().encode(texts)


class NoVectorsForBatches(CountingEmbeddings):
    """Returns no vectors for schema elements, as some providers do instead of failing."""

    async def encode(self, texts: list[str]) -> np.ndarray:
        if len(texts) > 1:
            self.calls.append(list(texts))
            return np.array([])
        return await super().encode(texts)


class TablesRepository(SchemaRepositoryPort):
    """A table list that a test changes between starts, as a migration would."""

    def __init__(self, tables: list[TableInfo]) -> None:
        self.database_url = URL
        self.schema_name = "public"
        self.tables = list(tables)
        self.refreshes = 0
        # Set when the database cannot be reached
        self.unreachable = False

    async def get_tables(self, schema_name: str | None = None) -> list[TableInfo]:
        if self.unreachable:
            raise RuntimeError("catalog query timed out")
        return list(self.tables)

    async def get_table_info(self, table_name: str, schema_name: str | None = None) -> TableInfo:
        return next(table for table in self.tables if table.name == table_name)

    async def search_tables(self, pattern: str) -> list[TableInfo]:
        return []

    async def get_related_tables(self, table_name: str) -> list[TableInfo]:
        return []

    async def get_schema_metadata(self) -> SchemaMetadata:
        raise NotImplementedError

    async def refresh_schema(self) -> None:
        self.refreshes += 1

    async def get_table_sample_data(self, table_name: str, limit: int = 5) -> list[dict[str, Any]]:
        return []

    async def execute_query(self, sql: str, limit: int = 100, timeout_seconds: int = 30) -> dict[str, Any]:
        raise AssertionError("nothing is executed")


# ── Tables ────────────────────────────────────────────────────────────────


def _table(
    name: str,
    columns: tuple[str, ...] = ("id", "status", "amount"),
    references: tuple[str, ...] = (),
    comment: str | None = None,
) -> TableInfo:
    return TableInfo(
        name=name,
        schema="public",
        columns=[{"name": column, "type": "integer" if column.endswith("id") else "text"} for column in columns],
        primary_keys=["id"],
        foreign_keys=[{"column": f"{target}_id", "ref_table": target, "ref_column": "id"} for target in references],
        indexes=[],
        description=comment,
    )


def _letters(number: int) -> str:
    """Three letters for a number: the embeddings read letters only."""
    return "".join(chr(ord("a") + number // 26**power % 26) for power in (2, 1, 0))


def _tables(count: int, start: int = 0) -> list[TableInfo]:
    """``count`` tables of four elements each (the table and three columns), sorted by name as PostgreSQL lists them."""
    tables = [_table(f"{TOPICS[number % len(TOPICS)]}_{_letters(number)}") for number in range(start, start + count)]
    return sorted(tables, key=lambda table: table.name)


def _related_tables() -> list[TableInfo]:
    """A table with five foreign key targets, whose order a set gives by the hash seed, and those targets."""
    targets = ("customers", "stores", "employees", "channels", "coupons")
    return [
        _table("orders", ("id", "total", *(f"{target}_id" for target in targets)), references=targets),
        *(_table(target, ("id", "name")) for target in targets),
        _table("refunds", ("id", "orders_id", "reason"), references=("orders",)),
    ]


# ── Helpers ───────────────────────────────────────────────────────────────


def _manager(tables: list[TableInfo], embeddings: EmbeddingProviderPort, **kwargs: Any) -> SchemaManager:  # noqa: ANN401
    return SchemaManager(TablesRepository(tables), embedding_provider=embeddings, **kwargs)


async def _started(tables: list[TableInfo], embeddings: EmbeddingProviderPort | None = None) -> SchemaManager:
    manager = _manager(tables, embeddings or CountingEmbeddings())
    await manager.initialize(PG)
    return manager


async def _fresh_build(tables: list[TableInfo], directory: Path) -> SchemaEmbeddingManager:
    """The index a first start with ``tables`` builds, in another directory."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("NLP2SQL_EMBEDDINGS_DIR", str(directory))
        return (await _started(tables)).embedding_manager


def _contents(index: SchemaEmbeddingManager) -> dict[str, Any]:
    total = index.index.ntotal
    return {
        "keys": [index.id_to_schema[idx]["key"] for idx in range(total)],
        "descriptions": [index.id_to_schema[idx]["description"] for idx in range(total)],
        "vectors": index.index.reconstruct_n(0, total) if total else np.zeros((0, CountingEmbeddings.DIMENSION)),
        "tfidf_texts": list(index.tfidf_texts),
    }


def _assert_same_index(index: SchemaEmbeddingManager, fresh: SchemaEmbeddingManager) -> None:
    synced, expected = _contents(index), _contents(fresh)
    assert synced["keys"] == expected["keys"]
    assert synced["descriptions"] == expected["descriptions"]
    assert np.array_equal(synced["vectors"], expected["vectors"])
    assert synced["tfidf_texts"] == expected["tfidf_texts"]
    assert index.index.ntotal == len(index.id_to_schema) == index.tfidf_matrix.shape[0]


def _texts_of(index: SchemaEmbeddingManager, tables: list[TableInfo]) -> list[str]:
    """The descriptions ``index`` holds for the elements of ``tables``, in its order."""
    names = {table.name for table in tables}
    return [
        info["description"]
        for _, info in sorted(index.id_to_schema.items())
        if info["element"].get("table_name", info["element"]["name"]) in names
    ]


def _files(directory: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(directory.iterdir())
        if path.name in INDEX_FILES
    }


def _write_as_an_older_version(directory: Path, version: str = "0.2.6", **more: Any) -> None:  # noqa: ANN401
    """Put the metadata that ``version`` wrote, a pickle file, in the place of the one of this version."""
    metadata = read_json(directory / "schema_metadata.json")
    texts = [metadata["id_to_schema"][idx]["description"] for idx in range(len(metadata["id_to_schema"]))]
    if version != "before TF-IDF":
        vectorizer, matrix = embedding_manager._fit_tfidf(texts)
        metadata.update(tfidf_vectorizer=vectorizer, tfidf_matrix=matrix, tfidf_texts=texts)
    if version != "0.2.6":
        del metadata["vectors_fingerprint"]
    (directory / "schema_metadata.pkl").write_bytes(pickle.dumps({**metadata, **more}))
    (directory / "schema_metadata.json").unlink()


async def _calls_per_question(manager: SchemaManager, embeddings: CountingEmbeddings) -> list[list[list[str]]]:
    calls = []
    for question in QUESTIONS:
        before = len(embeddings.calls)
        await manager.find_relevant_tables(question, PG)
        calls.append(embeddings.calls[before:])
    return calls


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]


@pytest.fixture
def embeddings_dir(isolated_caches: Path) -> Path:
    return isolated_caches / "embeddings"


@pytest.fixture
def index_dir(embeddings_dir: Path) -> Path:
    """Where the index of URL without filters is written."""
    return embeddings_dir / index_directory_name(URL, "public")


@pytest.fixture
def warnings_logged(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.WARNING, logger="nlp2sql")
    return caplog


# ── The issue: tables added, dropped or changed after the first index ────


@pytest.mark.asyncio
async def test_tables_added_are_embedded_once_and_questions_embed_only_the_question(
    index_dir: Path, tmp_path: Path
) -> None:
    await _started(_tables(500))
    added = _tables(200, start=500)
    every_table = sorted(_tables(500) + added, key=lambda table: table.name)

    embeddings = CountingEmbeddings()
    manager = await _started(every_table, embeddings)

    fresh = await _fresh_build(every_table, tmp_path / "fresh")
    # One call, with the texts of the added tables and nothing else
    assert embeddings.calls == [_texts_of(fresh, added)]
    assert len(embeddings.calls[0]) == 200 * 4
    _assert_same_index(manager.embedding_manager, fresh)
    # Each question embeds the question, not the tables (0.2.5: 201 calls)
    assert await _calls_per_question(manager, embeddings) == [[[question]] for question in QUESTIONS]


@pytest.mark.asyncio
async def test_dropped_tables_leave_the_index_without_any_call(index_dir: Path, tmp_path: Path) -> None:
    tables = _tables(60)
    await _started(tables)
    dropped = tables[10:25]
    remaining = [table for table in tables if table not in dropped]

    embeddings = CountingEmbeddings()
    manager = await _started(remaining, embeddings)

    index = manager.embedding_manager
    assert embeddings.calls == []
    assert {info["element"].get("table_name", info["element"]["name"]) for info in index.id_to_schema.values()} == {
        table.name for table in remaining
    }
    assert set(index.schema_to_id) == {info["key"] for info in index.id_to_schema.values()}
    # The TF-IDF row of each element is its own description
    assert index.tfidf_texts == [index.id_to_schema[idx]["description"] for idx in range(index.index.ntotal)]
    _assert_same_index(index, await _fresh_build(remaining, tmp_path / "fresh"))


@pytest.mark.asyncio
async def test_a_changed_table_embeds_only_its_changed_texts(index_dir: Path) -> None:
    tables = _tables(30)
    before = (await _started(tables)).embedding_manager
    changed = tables[7]
    tables[7] = _table(changed.name, ("id", "status", "amount", "region"), comment="Sales of the northern stores")

    embeddings = CountingEmbeddings()
    index = (await _started(tables, embeddings)).embedding_manager

    # The table's text (its comment and columns) and the new column's
    [[table_text, column_text]] = embeddings.calls
    assert table_text.startswith(
        f"Table {changed.name} | Sales of the northern stores | Columns: id, status, amount, region"
    )
    assert column_text.startswith(f"Column region | Column region in {changed.name}")
    # Every other element keeps its vector, bit for bit
    for key, idx in before.schema_to_id.items():
        if not key.endswith(f":table:{changed.name}"):
            assert np.array_equal(index.index.reconstruct(index.schema_to_id[key]), before.index.reconstruct(idx)), key


@pytest.mark.asyncio
async def test_a_start_with_no_change_embeds_and_writes_nothing(index_dir: Path) -> None:
    await _started(_tables(40))
    await _started(_tables(45))  # tables added since the index was built
    files = _files(index_dir)

    embeddings = CountingEmbeddings()
    manager = await _started(_tables(45), embeddings)

    assert embeddings.calls == []
    assert _files(index_dir) == files
    assert manager.embedding_manager.index.ntotal == 45 * 4


# ── The foreign key targets in the embedded text (hash seed) ──────────────


@pytest.mark.usefixtures("isolated_caches")
def test_the_foreign_key_targets_of_a_table_are_in_alphabetical_order() -> None:
    index = SchemaEmbeddingManager(database_url=URL, embedding_provider=None)
    element = {
        "type": "table",
        "name": "orders",
        "foreign_keys": [{"ref_table": name} for name in ("stores", "customers", "employees", "channels", "coupons")],
    }

    assert index._create_element_description(element) == (
        "Table orders | Related to: channels, coupons, customers, employees, stores"
    )


_START_IN_ANOTHER_PROCESS = """
import asyncio, json, sys
sys.path.insert(0, sys.argv[1])
from test_schema_index_sync import PG, CountingEmbeddings, _manager, _related_tables

async def start():
    embeddings = CountingEmbeddings()
    tables = [table for table in _related_tables() if table.name in json.loads(sys.argv[2])]
    await _manager(tables, embeddings).initialize(PG)
    print(json.dumps(embeddings.calls))

asyncio.run(start())
"""


def _start_in_another_process(tables: list[TableInfo], hash_seed: int) -> list[list[str]]:
    """The encode calls of a start with ``tables``, in a process with ``hash_seed``."""
    names = json.dumps([table.name for table in tables])
    run = subprocess.run(  # noqa: S603 (this test file, with the Python running the tests)
        [sys.executable, "-c", _START_IN_ANOTHER_PROCESS, str(Path(__file__).parent), names],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "PYTHONHASHSEED": str(hash_seed)},
    )
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_processes_with_other_hash_seeds_embed_only_what_changed(index_dir: Path) -> None:
    tables = _related_tables()
    refunds = tables[-1]
    _start_in_another_process(tables[:-1], hash_seed=0)

    # Another seed and a table added: only the added table is embedded (0.2.5's text of
    # orders, whose targets came in the order of a set, changed with the seed)
    [texts] = _start_in_another_process(tables, hash_seed=1)
    assert len(texts) == 1 + len(refunds.columns)
    assert all(text.startswith("Table refunds |") or text.endswith("In table: refunds") for text in texts)

    # And a third start, with a third seed, embeds and writes nothing
    files = _files(index_dir)
    assert _start_in_another_process(tables, hash_seed=2) == []
    assert _files(index_dir) == files


@pytest.mark.asyncio
async def test_an_index_written_with_the_targets_in_another_order_embeds_those_tables_again(
    index_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # What 0.2.5 stored under a hash seed that did not give the targets sorted
    original = SchemaEmbeddingManager._create_element_description

    def in_another_order(self: SchemaEmbeddingManager, element: dict[str, Any]) -> str:
        return re.sub(
            r"Related to: (.*)$",
            lambda match: "Related to: " + ", ".join(sorted(match.group(1).split(", "), reverse=True)),
            original(self, element),
        )

    tables = _related_tables()
    with monkeypatch.context() as patch:
        patch.setattr(SchemaEmbeddingManager, "_create_element_description", in_another_order)
        await _started(tables[:-1])

    embeddings = CountingEmbeddings()
    await _started(tables, embeddings)

    # orders, the one table with more than one target, and the table added
    [texts] = embeddings.calls
    assert [text for text in texts if text.startswith("Table ")] == [
        "Table orders | Table orders | Columns: id, total, customers_id, stores_id, employees_id, channels_id,"
        " coupons_id | Related to: channels, coupons, customers, employees, stores",
        "Table refunds | Table refunds | Columns: id, orders_id, reason | Related to: orders",
    ]
    assert [text for text in texts if not text.startswith("Table ")] == [
        f"Column {column} | Column {column} in refunds | Type: {kind} | In table: refunds"
        for column, kind in (("id", "integer"), ("orders_id", "integer"), ("reason", "text"))
    ]


# ── Failures of the embedding provider ────────────────────────────────────


@pytest.mark.asyncio
async def test_a_failed_sync_keeps_the_old_index_and_questions_embed_no_table(
    index_dir: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    await _started(_tables(20))
    files = _files(index_dir)

    embeddings = FailingOnBatches()
    manager = await _started(_tables(21), embeddings)

    assert len(embeddings.calls) == 1  # the sync's, which failed
    assert manager.embedding_manager.index.ntotal == 20 * 4
    assert _files(index_dir) == files
    assert any("Failed to bring the schema index up to date" in message for message in _warnings(warnings_logged))
    # The table without a vector is scored by its text: one call per question, the question
    embeddings.calls.clear()
    assert await _calls_per_question(manager, embeddings) == [[[question]] for question in QUESTIONS]

    # Without an index to fall back on, the error is raised, as the first build raised it
    shutil.rmtree(index_dir)
    with pytest.raises(SchemaException, match="provider down"):
        await _started(_tables(21), FailingOnBatches())


@pytest.mark.asyncio
async def test_an_empty_index_makes_questions_embed_nothing(index_dir: Path) -> None:
    embeddings = NoVectorsForBatches()
    manager = await _started(_tables(25), embeddings)

    assert manager.embedding_manager.index.ntotal == 0
    assert not (index_dir / "schema_index.faiss").exists()
    # The search of an empty index embeds no question, and the tables are scored by their text (0.2.5: 25 calls)
    assert await _calls_per_question(manager, embeddings) == [[], [], []]


@pytest.mark.asyncio
async def test_a_schema_index_given_to_the_manager_is_not_synced_and_embeds_no_table(index_dir: Path) -> None:
    # It may serve several sets of filters: its owner keeps it up to date
    index = SchemaEmbeddingManager(database_url=URL, embedding_provider=CountingEmbeddings())
    await _manager(_tables(20), CountingEmbeddings(), embedding_manager=index).initialize(PG)

    embeddings = CountingEmbeddings()
    index.embedding_provider = embeddings
    manager = _manager(_tables(22), embeddings, embedding_manager=index)
    await manager.initialize(PG)
    await manager.refresh_schema()

    assert embeddings.calls == []
    assert index.index.ntotal == 20 * 4
    assert await _calls_per_question(manager, embeddings) == [[[question]] for question in QUESTIONS]


# ── Tables that cannot be read ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_start_that_cannot_read_the_tables_uses_the_index_on_disk(
    index_dir: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    # As before 0.2.6, a start with a schema index needs no database: a catalog query that
    # times out does not fail it
    await _started(_tables(20))
    embeddings = CountingEmbeddings()
    manager = _manager(_tables(22), embeddings)
    manager.repository.unreachable = True

    await manager.initialize(PG)

    assert embeddings.calls == []
    assert manager.embedding_manager.index.ntotal == 20 * 4
    assert any("Failed to read the tables" in message for message in _warnings(warnings_logged))

    # Without an index to start with, the error is raised
    shutil.rmtree(index_dir)
    manager = _manager(_tables(22), CountingEmbeddings())
    manager.repository.unreachable = True
    with pytest.raises(SchemaException, match="catalog query timed out"):
        await manager.initialize(PG)


@pytest.mark.usefixtures("isolated_caches")
@pytest.mark.asyncio
async def test_a_refresh_that_cannot_read_the_tables_keeps_the_index(
    warnings_logged: pytest.LogCaptureFixture,
) -> None:
    manager = await _started(_tables(20))
    embeddings = CountingEmbeddings()
    manager.embedding_manager.embedding_provider = embeddings
    manager.repository.tables = _tables(22)
    manager.repository.unreachable = True

    await manager.refresh_schema()

    assert embeddings.calls == []
    assert manager.embedding_manager.index.ntotal == 20 * 4
    assert any("Failed to read the tables" in message for message in _warnings(warnings_logged))


# ── refresh_schema() ───────────────────────────────────────────────────────


@pytest.mark.usefixtures("isolated_caches")
@pytest.mark.asyncio
async def test_refresh_schema_brings_the_index_up_to_date(warnings_logged: pytest.LogCaptureFixture) -> None:
    embeddings = FailingOnBatches()
    manager = await _started(_tables(20), CountingEmbeddings())
    manager.embedding_manager.embedding_provider = embeddings
    manager.repository.tables = _tables(23)
    refreshes = manager.repository.refreshes

    # The provider fails: the old index is kept, with a warning, and nothing is raised
    await manager.refresh_schema()
    assert manager.embedding_manager.index.ntotal == 20 * 4
    assert any("Failed to bring the schema index up to date" in message for message in _warnings(warnings_logged))

    # It answers again
    working = CountingEmbeddings()
    manager.embedding_manager.embedding_provider = working
    await manager.refresh_schema()
    assert [len(texts) for texts in working.calls] == [3 * 4]
    assert manager.embedding_manager.index.ntotal == 23 * 4
    assert manager.repository.refreshes == refreshes + 1 + 1


@pytest.mark.usefixtures("isolated_caches")
@pytest.mark.asyncio
async def test_relevance_found_during_a_refresh_is_not_served_after_it() -> None:
    manager = await _started(_tables(20))
    embedding, release = asyncio.Event(), asyncio.Event()

    class Slow(CountingEmbeddings):
        async def encode(self, texts: list[str]) -> np.ndarray:
            if len(texts) > 1:
                embedding.set()
                await release.wait()
            return await super().encode(texts)

    manager.embedding_manager.embedding_provider = Slow()
    manager.repository.tables = [*_tables(20), _table("refund_notes", ("id", "refund", "note"))]
    refresh = asyncio.create_task(manager.refresh_schema())
    started = asyncio.create_task(embedding.wait())
    await asyncio.wait({refresh, started}, return_when=asyncio.FIRST_COMPLETED)
    assert started.done(), "refresh_schema() embedded nothing"
    # A question asked while the new table is embedded is answered with the old index
    await manager.find_relevant_tables("refund note", PG)
    assert manager._table_relevance_cache

    release.set()
    await refresh

    assert manager._table_relevance_cache == {}
    assert "postgres:table:refund_notes" in manager.embedding_manager.schema_to_id


# ── Files on disk ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_refresh_record_never_rewrites_the_index_metadata(index_dir: Path) -> None:
    # Before, the record of a refresh was a read and a rewrite of the index's metadata: a
    # process recording one while another saved the index put the old metadata back
    await _started(_tables(10))
    await _started(_tables(12))
    files = _files(index_dir)

    record_tables_refresh(URL, "public")

    assert _files(index_dir) == files
    assert not tables_refresh_due(URL, "public")
    assert set(json.loads((index_dir / "refresh_state.json").read_text())) == {"last_refresh", "refresh_interval_hours"}


@pytest.mark.usefixtures("isolated_caches")
def test_a_refresh_recorded_while_another_process_records_one_is_left_to_it(
    index_dir: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    index_dir.mkdir(parents=True)
    in_progress = index_dir / "refresh_state.json.tmp"
    in_progress.write_bytes(b"another record")

    record_tables_refresh(URL, "public")

    assert _warnings(warnings_logged) == []
    assert in_progress.read_bytes() == b"another record"
    assert not (index_dir / "refresh_state.json").exists()


@pytest.mark.asyncio
async def test_the_first_connect_after_0_2_5_reads_the_tables_once_and_embeds_nothing(index_dir: Path) -> None:
    # 0.2.5 kept the time of the last refresh in the index's metadata, where it is no longer
    # read: a refresh is due, which drops a table cache that this version does not read anyway
    await _started(_tables(10))
    (index_dir / "refresh_state.json").unlink()
    an_hour_ago = (datetime.now() - timedelta(hours=1)).isoformat()
    _write_as_an_older_version(index_dir, version="0.2.5", last_refresh=an_hour_ago)
    assert tables_refresh_due(URL, "public")

    embeddings = CountingEmbeddings()
    manager = await _started(_tables(10), embeddings)

    assert embeddings.calls == []
    assert manager.repository.refreshes == 1
    assert "last_refresh" not in read_json(index_dir / "schema_metadata.json")
    assert not tables_refresh_due(URL, "public")
    assert (await _started(_tables(10))).repository.refreshes == 0


@pytest.mark.parametrize("failing", ["index", "metadata"])
@pytest.mark.asyncio
async def test_a_save_that_fails_leaves_the_old_files_and_the_new_index_in_use(
    index_dir: Path, warnings_logged: pytest.LogCaptureFixture, failing: str
) -> None:
    await _started(_tables(10))
    files = _files(index_dir)
    fsync, synced = os.fsync, []

    def disk_full(descriptor: int) -> None:
        # The metadata is written and synced first, then the index
        synced.append(descriptor)
        if len(synced) == ["metadata", "index"].index(failing) + 1:
            raise OSError(28, "No space left on device")
        fsync(descriptor)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "fsync", disk_full)
        manager = await _started(_tables(12))

    # This process uses the new index; the files are the old ones, whole
    assert manager.embedding_manager.index.ntotal == 12 * 4
    assert any("could not be saved" in message for message in _warnings(warnings_logged))
    assert _files(index_dir) == files
    assert sorted(path.name for path in index_dir.iterdir()) == sorted([*INDEX_FILES, "refresh_state.json"])
    assert SchemaEmbeddingManager(database_url=URL, embedding_provider=CountingEmbeddings()).index.ntotal == 10 * 4


@pytest.mark.asyncio
async def test_metadata_saved_with_other_vectors_is_found_and_the_index_rebuilt(
    index_dir: Path, tmp_path: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    # A crash between the two replacements of a save, or another process's save between
    # them, leaves the new vectors with the old metadata. A renamed table keeps the count
    renamed = _tables(10)
    renamed[3] = _table("refund_zzz")
    renamed.sort(key=lambda table: table.name)
    await _started(_tables(10))
    old_metadata = (index_dir / "schema_metadata.json").read_bytes()
    await _started(renamed)
    (index_dir / "schema_metadata.json").write_bytes(old_metadata)

    embeddings = CountingEmbeddings()
    manager = await _started(renamed, embeddings)

    assert any("Schema index files not used" in message for message in _warnings(warnings_logged))
    assert [len(texts) for texts in embeddings.calls] == [10 * 4]
    _assert_same_index(manager.embedding_manager, await _fresh_build(renamed, tmp_path / "fresh"))


@pytest.mark.parametrize("next_start", ["at once", "an hour later"])
@pytest.mark.parametrize("stopped_before", ["schema_metadata.pkl", "schema_index.faiss"])
@pytest.mark.asyncio
async def test_a_save_stopped_between_its_replacements_costs_no_second_embedding(
    index_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    warnings_logged: pytest.LogCaptureFixture,
    stopped_before: str,
    next_start: str,
) -> None:
    # The first save over files of 0.2.5, which have no fingerprint, so only the count of
    # the elements can be checked, and a renamed table keeps it. The metadata is replaced
    # first, then the older one is deleted, then the vectors are replaced
    await _started(_tables(10))
    _write_as_an_older_version(index_dir, version="0.2.5")
    renamed = _tables(10)
    renamed[3] = _table("refund_zzz")
    renamed.sort(key=lambda table: table.name)
    replace, unlink = os.replace, Path.unlink

    def killed(source: Any, target: Any) -> None:  # noqa: ANN401
        if Path(target).name == stopped_before:
            raise OSError("killed")
        replace(source, target)

    def killed_before_the_older_is_deleted(path: Path, *, missing_ok: bool = False) -> None:
        if path.name == stopped_before:
            raise OSError("killed")
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr("nlp2sql.schema._index_files.keep_as_json", lambda metadata, *_files: (metadata, set()))
        patch.setattr(os, "replace", killed)
        patch.setattr(Path, "unlink", killed_before_the_older_is_deleted)
        await _started(renamed)
    assert (index_dir / "schema_index.faiss.tmp").exists()
    assert (index_dir / "schema_metadata.pkl").exists() == (stopped_before == "schema_metadata.pkl")
    if next_start == "an hour later":
        an_hour_ago = time.time() - 3600
        os.utime(index_dir / "schema_index.faiss.tmp", (an_hour_ago, an_hour_ago))

    warnings_logged.clear()
    embeddings = CountingEmbeddings()
    manager = await _started(renamed, embeddings)

    # Before the older metadata is deleted, it still goes with the vectors: only the renamed table is embedded
    at_once = next_start == "at once"
    old_pair = at_once and stopped_before == "schema_metadata.pkl"
    assert [len(texts) for texts in embeddings.calls] == ([4] if old_pair else [])
    assert _warnings(warnings_logged) == []
    _assert_same_index(manager.embedding_manager, await _fresh_build(renamed, index_dir.with_name("fresh")))
    if not at_once:
        assert sorted(path.name for path in index_dir.iterdir() if "refresh" not in path.name) == sorted(INDEX_FILES)


@pytest.mark.parametrize("damage", ["truncated index", "truncated metadata", "more vectors than elements"])
@pytest.mark.asyncio
async def test_damaged_index_files_are_built_again(
    index_dir: Path, tmp_path: Path, warnings_logged: pytest.LogCaptureFixture, damage: str
) -> None:
    await _started(_tables(10))
    if damage == "more vectors than elements":
        old_metadata = (index_dir / "schema_metadata.json").read_bytes()
        await _started(_tables(20))
        (index_dir / "schema_metadata.json").write_bytes(old_metadata)
    else:
        path = index_dir / ("schema_index.faiss" if damage == "truncated index" else "schema_metadata.json")
        path.write_bytes(path.read_bytes()[: path.stat().st_size // 2])

    embeddings = CountingEmbeddings()
    manager = await _started(_tables(20), embeddings)

    assert any("Schema index files not used" in message for message in _warnings(warnings_logged))
    assert [len(texts) for texts in embeddings.calls] == [20 * 4]
    _assert_same_index(manager.embedding_manager, await _fresh_build(_tables(20), tmp_path / "fresh"))
    assert await manager.embedding_manager.search_similar("refund amount", top_k=5, min_score=0.0)


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs a file the tests cannot read")
@pytest.mark.parametrize("name", INDEX_FILES)
@pytest.mark.asyncio
async def test_index_files_that_cannot_be_opened_stay_and_nothing_is_embedded(
    index_dir: Path, warnings_logged: pytest.LogCaptureFixture, name: str
) -> None:
    # Embedding the whole schema again would be paid, for files that a mode or a limit of
    # the system hides for a while
    await _started(_tables(20))
    files = _files(index_dir)
    (index_dir / name).chmod(0)
    try:
        embeddings = CountingEmbeddings()
        manager = await _started(_tables(22), embeddings)
        await manager.refresh_schema()

        # The tables are matched by their text
        relevant = await manager.find_relevant_tables("total refunds", PG)
        assert [name for name, _ in relevant] == ["refund_aai", "refund_aas"]
        assert await _calls_per_question(manager, embeddings) == [[], [], []]
        assert embeddings.calls == []
    finally:
        (index_dir / name).chmod(0o644)
    [warning] = _warnings(warnings_logged)
    assert "Schema index files cannot be opened" in warning
    assert str(index_dir / name) in warning
    assert _files(index_dir) == files

    await _started(_tables(22), embeddings)
    assert [len(texts) for texts in embeddings.calls] == [2 * 4]


@pytest.mark.asyncio
async def test_files_replaced_while_they_are_read_are_read_again(
    index_dir: Path, monkeypatch: pytest.MonkeyPatch, warnings_logged: pytest.LogCaptureFixture
) -> None:
    # Another process's save can replace the two files between the reads of this one, and
    # opening a file on a network disk can then fail once (tests/test_example_index.py has more)
    await _started(_tables(12))
    after = {name: (index_dir / name).read_bytes() for name in INDEX_FILES}
    await _started(_tables(10))
    open_file = Path.open

    def replaced() -> None:
        for name, content in after.items():
            (index_dir / name).write_bytes(content)

    def stale() -> None:
        raise OSError(70, "Stale file handle")

    before_each_opening = [lambda: None, replaced, stale]  # of the metadata, of the vectors, and again

    def meanwhile(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if path.name in INDEX_FILES and "r" in mode and before_each_opening:
            before_each_opening.pop(0)()
        return open_file(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", meanwhile)
    embeddings = CountingEmbeddings()
    manager = await _started(_tables(12), embeddings)

    assert embeddings.calls == []
    assert manager.embedding_manager.index.ntotal == 12 * 4
    assert _warnings(warnings_logged) == []


@pytest.mark.asyncio
async def test_files_left_by_an_interrupted_save_are_removed(index_dir: Path, embeddings_dir: Path) -> None:
    await _started(_tables(10))
    names = ("schema_index.faiss.tmp", "refresh_state.json.tmp", "schema_metadata.pkl.tmp")
    stale = [index_dir / name for name in names]
    in_progress = index_dir / "schema_metadata.json.tmp"
    in_progress.write_bytes(b"x" * 1024)
    an_hour_ago = time.time() - 3600
    for path in stale:
        path.write_bytes(b"x" * 1024)
        os.utime(path, (an_hour_ago, an_hour_ago))

    # A recent one may be another process's save, which is left alone
    await _started(_tables(10))
    assert all(path.exists() for path in (*stale, in_progress))

    os.utime(in_progress, (an_hour_ago, an_hour_ago))
    await _started(_tables(10))
    assert not any(path.exists() for path in (*stale, in_progress))

    in_progress.write_bytes(b"x" * 1024)
    result = CliRunner().invoke(cli, ["cache", "clear", "--embeddings", "--database-url", URL])
    assert result.exit_code == 0, result.output
    assert not index_dir.exists()


@pytest.mark.asyncio
async def test_two_processes_saving_one_index_at_once_leave_a_pair_that_is_used(
    index_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Workers that share the directory start together after a migration: both sync, and
    # both save. The second save truncated the first one's temporary files, and its
    # cleanup deleted them: the next start threw the pair away and embedded everything
    caplog.set_level(logging.INFO, logger="nlp2sql")
    await _started(_tables(10))
    other = await _fresh_build(_tables(11), tmp_path / "other")
    other.index_path = index_dir
    # The lock of one process does not hold between two processes
    monkeypatch.setattr(embedding_manager, "_SAVE_LOCK", threading.RLock())
    fsync = os.fsync

    def other_process_saves_meanwhile(descriptor: int) -> None:
        monkeypatch.setattr(os, "fsync", fsync)
        asyncio.run(other._save_index())
        fsync(descriptor)

    monkeypatch.setattr(os, "fsync", other_process_saves_meanwhile)
    await _started(_tables(12))

    assert any("another process is saving it" in record.getMessage() for record in caplog.records)
    caplog.clear()
    embeddings = CountingEmbeddings()
    manager = await _started(_tables(12), embeddings)
    assert embeddings.calls == []
    assert _warnings(caplog) == []
    _assert_same_index(manager.embedding_manager, await _fresh_build(_tables(12), tmp_path / "fresh"))


@pytest.mark.asyncio
async def test_a_save_waits_for_no_other_save_but_replaces_files_a_crash_left(
    index_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="nlp2sql")
    manager = await _started(_tables(10))
    # Another process is saving the index: this one goes on with its new index unsaved
    temporary = index_dir / "schema_metadata.json.tmp"
    temporary.write_bytes(b"another save")
    manager.repository.tables = _tables(11)
    await manager.refresh_schema()

    assert manager.embedding_manager.index.ntotal == 11 * 4
    assert any("another process is saving it" in record.getMessage() for record in caplog.records)
    assert _warnings(caplog) == []
    assert temporary.read_bytes() == b"another save"
    assert SchemaEmbeddingManager(database_url=URL, embedding_provider=CountingEmbeddings()).index.ntotal == 10 * 4

    # Ten minutes later, the file was left by a crash
    an_hour_ago = time.time() - 3600
    os.utime(temporary, (an_hour_ago, an_hour_ago))
    manager.repository.tables = _tables(12)
    await manager.refresh_schema()

    assert not temporary.exists()
    assert SchemaEmbeddingManager(database_url=URL, embedding_provider=CountingEmbeddings()).index.ntotal == 12 * 4


@pytest.mark.asyncio
async def test_a_schema_index_given_to_the_manager_is_built_while_another_process_saves_it(
    index_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="nlp2sql")
    index_dir.mkdir(parents=True)
    in_progress = index_dir / "schema_index.faiss.tmp"
    in_progress.write_bytes(b"another save")
    index = SchemaEmbeddingManager(database_url=URL, embedding_provider=CountingEmbeddings())

    await _manager(_tables(10), CountingEmbeddings(), embedding_manager=index).initialize(PG)

    assert index.index.ntotal == 10 * 4
    assert any("another process is saving it" in record.getMessage() for record in caplog.records)
    # This save removed its own temporary file, and only its own
    assert sorted(path.name for path in index_dir.iterdir()) == ["refresh_state.json", "schema_index.faiss.tmp"]
    assert in_progress.read_bytes() == b"another save"


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs a directory the tests cannot write")
@pytest.mark.asyncio
async def test_a_directory_that_is_not_writable_is_not_synced_and_nothing_is_embedded(
    index_dir: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    # A prebuilt index in a read-only image, say: embedding the change every start, to
    # throw it away, would cost a request each time
    await _started(_tables(20))
    files = _files(index_dir)
    index_dir.chmod(0o555)
    try:
        embeddings = CountingEmbeddings()
        manager = await _started(_tables(22), embeddings)

        assert embeddings.calls == []
        assert manager.embedding_manager.index.ntotal == 20 * 4
        assert any("not writable" in message for message in _warnings(warnings_logged))
        assert await _calls_per_question(manager, embeddings) == [[[question]] for question in QUESTIONS]
    finally:
        index_dir.chmod(0o755)
    assert _files(index_dir) == files


@pytest.mark.asyncio
async def test_a_disk_without_room_for_the_save_is_not_synced_and_nothing_is_embedded(
    index_dir: Path, monkeypatch: pytest.MonkeyPatch, warnings_logged: pytest.LogCaptureFixture
) -> None:
    # The save writes a copy of both files before replacing them: with a full disk, the
    # change embedded at each start was thrown away at each start
    await _started(_tables(20))
    files = _files(index_dir)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(total=2**40, used=2**40, free=4096))

    embeddings = CountingEmbeddings()
    manager = await _started(_tables(22), embeddings)

    assert embeddings.calls == []
    assert manager.embedding_manager.index.ntotal == 20 * 4
    assert any("Too little free space" in message for message in _warnings(warnings_logged))
    assert await _calls_per_question(manager, embeddings) == [[[question]] for question in QUESTIONS]
    assert _files(index_dir) == files

    # With room for it, the next start embeds the two tables
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(total=2**40, used=0, free=2**40))
    embeddings = CountingEmbeddings()
    await _started(_tables(22), embeddings)
    assert [len(texts) for texts in embeddings.calls] == [2 * 4]


@pytest.mark.asyncio
async def test_an_empty_table_list_leaves_the_index_as_it_is(
    index_dir: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    # A schema emptied during a migration, or a visibility blip on Redshift: the next
    # start with the tables back would embed them all again
    manager = await _started(_tables(20))
    files = _files(index_dir)
    manager.repository.tables = []

    await manager.refresh_schema()

    assert manager.embedding_manager.index.ntotal == 20 * 4
    assert _files(index_dir) == files
    assert any("No schema elements to index" in message for message in _warnings(warnings_logged))


@pytest.mark.asyncio
async def test_an_index_without_tf_idf_gets_it_without_embedding_anything(index_dir: Path) -> None:
    await _started(_tables(10))
    _write_as_an_older_version(index_dir, version="before TF-IDF")

    embeddings = CountingEmbeddings()
    manager = await _started(_tables(10), embeddings)

    assert embeddings.calls == []
    index = manager.embedding_manager
    assert index.tfidf_matrix.shape[0] == index.index.ntotal == 10 * 4


@pytest.mark.asyncio
async def test_a_tf_idf_that_cannot_be_fitted_leaves_the_old_index(
    index_dir: Path, monkeypatch: pytest.MonkeyPatch, warnings_logged: pytest.LogCaptureFixture
) -> None:
    before = (await _started(_tables(10))).embedding_manager
    files = _files(index_dir)
    fit_transform = TfidfVectorizer.fit_transform

    def failing(self: TfidfVectorizer, texts: list[str]) -> Any:  # noqa: ANN401
        if len(texts) == 12 * 4:
            raise MemoryError("TF-IDF")
        return fit_transform(self, texts)

    monkeypatch.setattr(TfidfVectorizer, "fit_transform", failing)
    index = (await _started(_tables(12))).embedding_manager

    assert any("Failed to bring the schema index up to date" in message for message in _warnings(warnings_logged))
    assert _contents(index)["keys"] == _contents(before)["keys"]
    assert index.tfidf_matrix.shape[0] == index.index.ntotal == 10 * 4
    assert _files(index_dir) == files


@pytest.mark.usefixtures("isolated_caches")
@pytest.mark.asyncio
async def test_the_index_is_built_and_saved_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    threads: list[str] = []
    write_index, fit_transform = faiss.write_index, TfidfVectorizer.fit_transform

    def writing(*args: Any) -> None:  # noqa: ANN401
        threads.append(threading.current_thread().name)
        write_index(*args)

    def fitting(self: TfidfVectorizer, texts: list[str]) -> Any:  # noqa: ANN401
        threads.append(threading.current_thread().name)
        return fit_transform(self, texts)

    monkeypatch.setattr(faiss, "write_index", writing)
    monkeypatch.setattr(TfidfVectorizer, "fit_transform", fitting)
    await _started(_tables(10))

    # One TF-IDF fit and one index written, neither on the event loop's thread
    assert len(threads) == 1 + 1
    assert threading.main_thread().name not in threads


# ── Schema filters and database types ─────────────────────────────────────


@pytest.mark.asyncio
async def test_an_index_with_filters_holds_exactly_the_tables_they_keep(embeddings_dir: Path, index_dir: Path) -> None:
    tables = _tables(30)
    kept = [table.name for table in tables[:5]]
    await _started(tables)
    filters = {"include_tables": kept}
    # An index of every table where the filters look for theirs, as 0.2.4 wrote it
    shutil.copytree(index_dir, embeddings_dir / index_directory_name(URL, "public", filters))

    embeddings = CountingEmbeddings()
    manager = _manager(tables, embeddings, schema_filters=filters)
    await manager.initialize(PG)

    assert embeddings.calls == []
    index = manager.embedding_manager
    assert {info["element"].get("table_name", info["element"]["name"]) for info in index.id_to_schema.values()} == set(
        kept
    )


@pytest.mark.asyncio
async def test_a_database_type_given_otherwise_reuses_every_vector(index_dir: Path) -> None:
    # The directory is named after the URL, the keys after the database type
    await _started(_tables(10))

    embeddings = CountingEmbeddings()
    manager = _manager(_tables(10), embeddings)
    await manager.initialize(DatabaseType.REDSHIFT)

    assert embeddings.calls == []
    assert {key.split(":")[0] for key in manager.embedding_manager.schema_to_id} == {"redshift"}


@pytest.mark.asyncio
async def test_get_table_embeddings_can_leave_out_the_tables_without_a_vector(index_dir: Path) -> None:
    index = (await _started(_tables(3))).embedding_manager
    embeddings = CountingEmbeddings()
    index.embedding_provider = embeddings
    names = [table.name for table in _tables(3)] + ["not_indexed"]

    without = await index.get_table_embeddings(names, PG, encode_missing=False)
    assert list(without) == names[:3]
    assert embeddings.calls == []

    # By default it is embedded, as before
    with_it = await index.get_table_embeddings(names, PG)
    assert list(with_it) == names
    assert embeddings.calls == [["Table not_indexed"]]
