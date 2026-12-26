"""The first start after an upgrade from 0.2.6 or earlier: the pickle files it wrote are replaced by JSON.

The vectors of the schema index and of the few-shot examples are kept: embedding them again
costs a paid request per batch with OpenAI embeddings. The table list is read again from
the database (tests/test_tables_cache.py). No provider is called.
"""

import os
import pickle
import shutil
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from test_cache_files import BUILT, OBJECTS
from test_schema_index_sync import (
    PG,
    QUESTIONS,
    URL,
    CountingEmbeddings,
    _assert_same_index,
    _fresh_build,
    _started,
    _table,
    _tables,
    _warnings,
    _write_as_an_older_version,
)

from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.cli import cli
from nlp2sql.core.entities import DatabaseType
from nlp2sql.schema.embedding_manager import SchemaEmbeddingManager
from nlp2sql.schema.example_store import ExampleStore
from nlp2sql.schema.manager import tables_refresh_due
from nlp2sql.utils.cache_files import read_json
from nlp2sql.utils.storage import index_directory_name

INDEX = index_directory_name(URL, "public")
EXAMPLES = [
    {"question": "Total sales by store", "sql": "SELECT SUM(total) FROM sales", "database_type": "postgres"},
    {"question": "Total refunds by store", "sql": "SELECT SUM(total) FROM refunds", "database_type": "postgres"},
    {"question": "Total invoices by store", "sql": "SELECT SUM(total) FROM invoices", "database_type": "postgres"},
]


@pytest.fixture
def index_dir(isolated_caches: Path) -> Path:
    return isolated_caches / "embeddings" / INDEX


@pytest.fixture
def examples_dir(isolated_caches: Path) -> Path:
    return isolated_caches / "examples" / INDEX


@pytest.fixture
def warnings_logged(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level("WARNING", logger="nlp2sql")
    return caplog


def _names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir() if path.name != "refresh_state.json")


# ── The schema index ──────────────────────────────────────────────────────


@pytest.mark.parametrize("version", ["0.2.6", "0.2.5"])
@pytest.mark.asyncio
async def test_a_schema_index_of_an_older_version_is_kept(
    index_dir: Path, warnings_logged: pytest.LogCaptureFixture, version: str
) -> None:
    before = (await _started(_tables(20))).embedding_manager
    found = [await before.search_similar(question, top_k=8, min_score=0.0) for question in QUESTIONS]
    vectors = (index_dir / "schema_index.faiss").read_bytes()
    _write_as_an_older_version(index_dir, version)

    embeddings = CountingEmbeddings()
    after = (await _started(_tables(20), embeddings)).embedding_manager

    assert embeddings.calls == []
    assert _warnings(warnings_logged) == []
    assert _names(index_dir) == ["schema_index.faiss", "schema_metadata.json"]
    assert (index_dir / "schema_index.faiss").read_bytes() == vectors
    assert after.id_to_schema == before.id_to_schema
    _assert_same_index(after, before)
    assert [await after.search_similar(question, top_k=8, min_score=0.0) for question in QUESTIONS] == found


@pytest.mark.asyncio
async def test_tables_changed_since_the_older_version_cost_only_their_own_texts(
    index_dir: Path, tmp_path: Path
) -> None:
    await _started(_tables(20))
    _write_as_an_older_version(index_dir)

    embeddings = CountingEmbeddings()
    after = (await _started(_tables(22), embeddings)).embedding_manager

    assert [len(texts) for texts in embeddings.calls] == [2 * 4]
    assert _names(index_dir) == ["schema_index.faiss", "schema_metadata.json"]
    _assert_same_index(after, await _fresh_build(_tables(22), tmp_path / "fresh"))


@pytest.mark.asyncio
async def test_the_index_that_0_2_6_saved_after_a_downgrade_is_used(index_dir: Path, tmp_path: Path) -> None:
    # 0.2.6 finds no metadata of its own, builds its index again, and leaves the JSON file
    await _started(_tables(10))
    newer = (index_dir / "schema_metadata.json").read_bytes()
    await _started(_tables(12))
    _write_as_an_older_version(index_dir)
    (index_dir / "schema_metadata.json").write_bytes(newer)

    embeddings = CountingEmbeddings()
    after = (await _started(_tables(12), embeddings)).embedding_manager

    assert embeddings.calls == []
    _assert_same_index(after, await _fresh_build(_tables(12), tmp_path / "fresh"))
    assert _names(index_dir) == ["schema_index.faiss", "schema_metadata.json"]


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs a directory the tests cannot write")
@pytest.mark.asyncio
async def test_an_index_of_an_older_version_in_a_read_only_directory_is_used(index_dir: Path) -> None:
    await _started(_tables(10))
    _write_as_an_older_version(index_dir)
    index_dir.chmod(0o555)
    try:
        embeddings = CountingEmbeddings()
        after = (await _started(_tables(10), embeddings)).embedding_manager
    finally:
        index_dir.chmod(0o755)

    assert embeddings.calls == []
    assert after.index.ntotal == after.tfidf_matrix.shape[0] == 10 * 4
    assert _names(index_dir) == ["schema_index.faiss", "schema_metadata.pkl"]


@pytest.mark.asyncio
async def test_a_save_deletes_the_metadata_of_an_older_version_before_it_replaces_the_vectors(
    index_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first start could not write (a full disk, say): the old file is still there when
    # an index with other vectors is saved
    await _started(_tables(10))
    _write_as_an_older_version(index_dir)
    with monkeypatch.context() as patch:
        patch.setattr("nlp2sql.schema.embedding_manager.keep_as_json", lambda metadata, *_files: (metadata, set()))
        manager = await _started(_tables(10))
    assert (index_dir / "schema_metadata.pkl").exists()
    replace, there = os.replace, {}

    def noting(source: Any, target: Any) -> None:  # noqa: ANN401
        there[Path(target).name] = (index_dir / "schema_metadata.pkl").exists()
        replace(source, target)

    monkeypatch.setattr(os, "replace", noting)
    manager.repository.tables = _tables(11)
    await manager.refresh_schema()

    assert there["schema_metadata.json"] is True
    assert there["schema_index.faiss"] is False


@pytest.mark.asyncio
async def test_an_element_that_held_an_object_is_built_again_without_embedding_it(
    index_dir: Path, tmp_path: Path
) -> None:
    # A repository of your own may give types and names that are objects: the old file
    # cannot give them back, the tables can
    tables = [_table("stores"), _table("orders", comment="Sales")]
    await _started(tables)
    metadata = read_json(index_dir / "schema_metadata.json")
    metadata["id_to_schema"][0]["element"]["name"] = date(2026, 1, 1)
    _write_as_an_older_version(index_dir, id_to_schema=metadata["id_to_schema"])

    embeddings = CountingEmbeddings()
    after = (await _started(tables, embeddings)).embedding_manager

    assert embeddings.calls == []
    assert after.id_to_schema[0]["element"]["name"] == "stores"
    _assert_same_index(after, await _fresh_build(tables, tmp_path / "fresh"))


@pytest.mark.parametrize("looks", range(5))
@pytest.mark.parametrize("kind", ["schema", "examples"])
@pytest.mark.asyncio
async def test_files_that_another_process_converts_meanwhile_are_used(
    index_dir: Path, examples_dir: Path, monkeypatch: pytest.MonkeyPatch, kind: str, looks: int
) -> None:
    async def start(embeddings: CountingEmbeddings) -> SchemaEmbeddingManager | ExampleStore:
        if kind == "schema":
            return (await _started(_tables(5), embeddings)).embedding_manager
        return await _store(EXAMPLES, embeddings)

    directory = index_dir if kind == "schema" else examples_dir
    old, new = directory / f"{kind}_metadata.pkl", directory / f"{kind}_metadata.json"
    before = await start(CountingEmbeddings())
    converted = new.read_bytes()
    if kind == "schema":
        _write_as_an_older_version(directory)
    else:
        _write_examples_as_0_2_6(directory, before)
    looked = []

    def then_converted(method: Callable[..., Any]) -> Callable[..., Any]:
        def look(path: Path, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if path in (old, new):
                looked.append(path)
                if len(looked) == looks + 1:
                    new.write_bytes(converted)
                    old.unlink()
            return method(path, *args, **kwargs)

        return look

    # The other process has converted the file just before this one looks for the first
    # time, the second, and so on
    for name in ("exists", "open"):
        monkeypatch.setattr(Path, name, then_converted(getattr(Path, name)))
    embeddings = CountingEmbeddings()
    after = await start(embeddings)

    assert embeddings.calls == []
    assert after.index.ntotal == before.index.ntotal
    assert _names(directory) == [f"{kind}_index.faiss", new.name]


# ── The examples ──────────────────────────────────────────────────────────


async def _store(examples: list[dict[str, Any]], embeddings: CountingEmbeddings | None = None) -> ExampleStore:
    store = ExampleStore(embedding_provider=embeddings or CountingEmbeddings(), database_url=URL)
    await store.add_examples(examples)
    return store


def _write_examples_as_0_2_6(directory: Path, store: ExampleStore) -> None:
    metadata = {"id_to_example": store.id_to_example, "example_to_id": store.example_to_id, "next_id": store._next_id}
    provider = {"saved_at": "2026-12-24T10:00:00", "provider_type": "counting", "embedding_dimension": 32}
    (directory / "examples_metadata.pkl").write_bytes(pickle.dumps({**metadata, **provider}))
    (directory / "examples_metadata.json").unlink()


@pytest.mark.asyncio
async def test_the_examples_of_an_older_version_are_kept(
    examples_dir: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    before = await _store(EXAMPLES)
    found = await before.search_similar("Total refunds by store", min_score=0.0)
    _write_examples_as_0_2_6(examples_dir, before)

    embeddings = CountingEmbeddings()
    after = await _store(EXAMPLES, embeddings)

    assert embeddings.calls == []
    assert _warnings(warnings_logged) == []
    assert _names(examples_dir) == ["examples_index.faiss", "examples_metadata.json"]
    assert after.id_to_example == before.id_to_example
    assert await after.search_similar("Total refunds by store", min_score=0.0) == found
    # And with the file this version wrote
    assert (await _store([])).id_to_example == before.id_to_example


@pytest.mark.asyncio
async def test_the_examples_that_0_2_6_saved_after_a_downgrade_are_used(examples_dir: Path) -> None:
    await _store(EXAMPLES[:1])
    newer = (examples_dir / "examples_metadata.json").read_bytes()
    _write_examples_as_0_2_6(examples_dir, await _store(EXAMPLES))
    (examples_dir / "examples_metadata.json").write_bytes(newer)

    embeddings = CountingEmbeddings()
    store = await _store(EXAMPLES, embeddings)

    assert embeddings.calls == []
    assert len(store.id_to_example) == store.index.ntotal == len(EXAMPLES)


@pytest.mark.asyncio
async def test_a_save_of_the_examples_deletes_the_metadata_of_an_older_version(
    examples_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first start could not write, and left the old file: 0.2.6 would take it with the
    # vectors saved now
    _write_examples_as_0_2_6(examples_dir, await _store(EXAMPLES[:2]))
    monkeypatch.setattr("nlp2sql.schema.example_store.keep_as_json", lambda metadata, *_files: (metadata, set()))
    store = await _store([])
    assert _names(examples_dir) == ["examples_index.faiss", "examples_metadata.pkl"]

    await store.add_examples(EXAMPLES)

    assert _names(examples_dir) == ["examples_index.faiss", "examples_metadata.json"]
    assert (await _store([])).id_to_example == store.id_to_example


@pytest.mark.asyncio
async def test_a_date_in_the_metadata_of_an_older_example_is_lost_with_a_warning(
    examples_dir: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    dated = [{**EXAMPLES[0], "metadata": {"reviewed": date(2026, 1, 1), "metrics": ("sales",)}}]
    store = await _store(dated)
    # This version keeps it
    assert (await _store([])).id_to_example == store.id_to_example
    _write_examples_as_0_2_6(examples_dir, store)

    metadata = (await _store(dated)).id_to_example[0]["example"]["metadata"]

    assert metadata["reviewed"] == ""
    assert metadata["metrics"] == ("sales",)
    assert any("not read from the file of an older version" in message for message in _warnings(warnings_logged))


@pytest.mark.asyncio
async def test_metadata_of_an_example_that_json_cannot_keep_is_saved_as_text(
    examples_dir: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    source = Path("reports") / "sales.sql"
    store = await _store([{**EXAMPLES[0], "metadata": {"source": source}}])

    assert store.id_to_example[0]["example"]["metadata"]["source"] == source
    assert any("saved as text" in message for message in _warnings(warnings_logged))
    assert (await _store([])).id_to_example[0]["example"]["metadata"]["source"] == str(source)


# ── Objects named in the files ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_no_cache_file_builds_an_object_wherever_it_is(
    index_dir: Path, examples_dir: Path, isolated_caches: Path
) -> None:
    await _started(_tables(3))
    await _store(EXAMPLES)
    repository = PostgreSQLRepository(URL)
    repository._save_tables_to_cache(_tables(3), "public")
    tables = repository._get_tables_cache_path("public")
    BUILT.clear()
    (index_dir / "refresh_state.json").unlink()
    for file in (index_dir / "schema_metadata.json", examples_dir / "examples_metadata.json", tables):
        file.write_bytes(OBJECTS["REDUCE"])
        file.with_suffix(".pkl").write_bytes(OBJECTS["REDUCE"])

    assert tables_refresh_due(URL, "public")
    assert repository._load_tables_from_cache("public") is None
    assert SchemaEmbeddingManager(database_url=URL, embedding_provider=CountingEmbeddings()).index.ntotal == 0
    with pytest.raises(Exception, match=r"."):
        await _store([])
    assert CliRunner().invoke(cli, ["cache", "info"]).exit_code == 0
    assert BUILT == []
    shutil.rmtree(isolated_caches / "embeddings")
