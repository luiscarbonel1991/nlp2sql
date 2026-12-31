"""An index of few-shot examples that cannot be used is built again, and never pairs a question with other SQL (#188).

A crash or a full disk during a save left a file cut, or one of the two files new next to
one old. Every connect(examples=[...]) then failed until the cache was cleared, or a
question got the SQL of another example. The store now starts empty with a warning, as the
schema index does (tests/test_schema_index_sync.py), and embeds the examples it is given.
Its first save moves the old files aside: no database can give back the examples they hold.
"""

import asyncio
import contextlib
import io
import itertools
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from click.testing import CliRunner
from test_cache_upgrade import _write_examples_as_0_2_6
from test_schema_index_sync import CountingEmbeddings, FailingOnBatches, _warnings

import nlp2sql
from nlp2sql.cli import cli
from nlp2sql.exceptions import SchemaException
from nlp2sql.schema import _index_files, example_store
from nlp2sql.schema.example_store import ExampleStore
from nlp2sql.utils import storage
from nlp2sql.utils.storage import index_directory_name

URL = "postgresql://analyst:s3cret@db.example.com:5432/cafe"
INDEX, METADATA, OLD_METADATA = "examples_index.faiss", "examples_metadata.json", "examples_metadata.pkl"
DAMAGED = ".damaged"
TOPICS = ("sales", "stock", "staff", "loyalty", "payment", "supplier", "shipment", "invoice", "refund", "campaign")


def _example(topic: str) -> dict[str, Any]:
    return {"question": f"How many {topic} rows", "sql": f"SELECT COUNT(*) FROM {topic}", "database_type": "postgres"}  # noqa: S608 - a name of TOPICS


EXAMPLES = [_example(topic) for topic in TOPICS[:5]]
REVENUE = {"question": "Total revenue of orders", "sql": "SELECT SUM(total) FROM orders", "database_type": "postgres"}
PRICES = {
    "question": "Products by price",
    "sql": "SELECT name FROM products ORDER BY price",
    "database_type": "postgres",
}


pytestmark = pytest.mark.usefixtures("isolated_caches")


@pytest.fixture
def directory(isolated_caches: Path) -> Path:
    return isolated_caches / "examples" / index_directory_name(URL, "public")


@pytest.fixture
def warnings_logged(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level("WARNING", logger="nlp2sql")
    return caplog


def _opened(embeddings: CountingEmbeddings | None = None) -> ExampleStore:
    return ExampleStore(embedding_provider=embeddings or CountingEmbeddings(), database_url=URL)


async def _store(examples: list[dict[str, Any]], embeddings: CountingEmbeddings | None = None) -> ExampleStore:
    """What connect(examples=[...]) does: open the store, and add the examples it is given."""
    store = _opened(embeddings)
    await store.add_examples(examples)
    return store


def _files(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.iterdir()}


def _put(directory: Path, files: dict[str, bytes]) -> None:
    for path in directory.iterdir():
        path.unlink()
    for name, content in files.items():
        (directory / name).write_bytes(content)


def _an_hour_old(path: Path) -> None:
    an_hour_ago = time.time() - 3600
    os.utime(path, (an_hour_ago, an_hour_ago))


async def _assert_each_question_finds_its_sql(store: ExampleStore, examples: list[dict[str, Any]]) -> None:
    assert store.index.ntotal == len(store.id_to_example) == len(store.example_to_id) == len(examples)
    for example in examples:
        text = store._create_example_embedding_text(store._enrich_example(example))
        [found] = await store.search_similar(text, top_k=1)
        assert (found["question"], found["sql"]) == (example["question"], example["sql"])
        assert found["similarity_score"] == pytest.approx(1.0, abs=1e-5)


async def _assert_built_again(
    directory: Path, examples: list[dict[str, Any]], warnings_logged: pytest.LogCaptureFixture
) -> str:
    """The next connect warns once and embeds its examples in one call; the one after it does neither.

    The files it did not use are kept under other names. Returns the warning.
    """
    unused = _files(directory)
    warnings_logged.clear()
    embeddings = CountingEmbeddings()
    store = await _store(examples, embeddings)

    [warning] = _warnings(warnings_logged)
    assert "Example index files not used" in warning
    assert str(store.index_path) in warning
    assert "adding .damaged to their names" in warning
    assert [len(texts) for texts in embeddings.calls] == [len(examples)]
    files = _files(directory)
    assert sorted(files) == sorted([INDEX, METADATA, *(name + DAMAGED for name in unused)])
    assert {name: files[name + DAMAGED] for name in unused} == unused
    await _assert_each_question_finds_its_sql(store, examples)

    warnings_logged.clear()
    embeddings = CountingEmbeddings()
    await _assert_each_question_finds_its_sql(await _store(examples, embeddings), examples)
    assert [len(texts) for texts in embeddings.calls] == [1] * len(examples)  # the searches
    assert _warnings(warnings_logged) == []
    assert _files(directory) == files
    return warning


# ── Files that cannot be used ─────────────────────────────────────────────


@pytest.mark.parametrize("version", ["this version", "0.2.6"])
@pytest.mark.parametrize("left", ["empty", "cut in half"])
@pytest.mark.parametrize("damaged", ["index", "metadata"])
@pytest.mark.asyncio
async def test_a_damaged_file_is_built_again(
    directory: Path, warnings_logged: pytest.LogCaptureFixture, damaged: str, left: str, version: str
) -> None:
    store = await _store(EXAMPLES)
    if version == "0.2.6":
        _write_examples_as_0_2_6(directory, store)
    metadata = OLD_METADATA if version == "0.2.6" else METADATA
    path = directory / (INDEX if damaged == "index" else metadata)
    path.write_bytes(path.read_bytes()[: 0 if left == "empty" else path.stat().st_size // 2])

    warning = await _assert_built_again(directory, EXAMPLES, warnings_logged)

    assert f"{path.name} cannot be read" in warning
    assert (f"{metadata} is whole: it holds every question and SQL (5)" in warning) == (damaged == "index")


@pytest.mark.parametrize("version", ["this version", "0.2.6"])
@pytest.mark.parametrize("newer", ["index", "metadata"])
@pytest.mark.asyncio
async def test_an_index_and_metadata_of_two_saves_are_not_used(
    directory: Path, warnings_logged: pytest.LogCaptureFixture, newer: str, version: str
) -> None:
    async def saved(examples: list[dict[str, Any]]) -> dict[str, bytes]:
        store = await _store(examples)
        if version == "0.2.6":
            _write_examples_as_0_2_6(directory, store)
        return _files(directory)

    metadata = OLD_METADATA if version == "0.2.6" else METADATA
    before = await saved(EXAMPLES)
    after = await saved([*EXAMPLES, REVENUE])
    index_from, metadata_from = (after, before) if newer == "index" else (before, after)
    _put(directory, {INDEX: index_from[INDEX], metadata: metadata_from[metadata]})

    # Before, the example added here took the place of the lost one: the question about
    # revenue got the SQL of the prices
    warning = await _assert_built_again(directory, [*EXAMPLES, PRICES], warnings_logged)

    assert f"{metadata} is whole: it holds every question and SQL ({5 if newer == 'index' else 6})" in warning


@pytest.mark.asyncio
async def test_metadata_of_as_many_other_examples_is_not_used(
    directory: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    await _store([*EXAMPLES, REVENUE])
    metadata = (directory / METADATA).read_bytes()
    (directory / INDEX).unlink()
    (directory / METADATA).unlink()
    await _store([*EXAMPLES, PRICES])
    (directory / METADATA).write_bytes(metadata)

    await _assert_built_again(directory, [*EXAMPLES, PRICES], warnings_logged)


@pytest.mark.asyncio
async def test_one_other_example_among_many_is_found(
    directory: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    # The fingerprint of the schema index reads 256 vectors, evenly spaced, and would miss
    # this one: that of the examples reads each one
    place = 302
    assert place not in {int(row) for row in np.linspace(0, 600, num=256)}
    many = [
        {**_example(topic), "question": f"How many {topic} rows {'x' * number}"}
        for number in range(1, 61)
        for topic in TOPICS
    ]
    await _store([*many[:place], REVENUE, *many[place:]])
    metadata = (directory / METADATA).read_bytes()
    (directory / INDEX).unlink()
    await _store([*many[:place], PRICES, *many[place:]])
    (directory / METADATA).write_bytes(metadata)

    warnings_logged.clear()
    assert _opened().index.ntotal == 0
    assert len(_warnings(warnings_logged)) == 1


@pytest.mark.asyncio
async def test_a_store_that_is_not_given_the_examples_again_stays_empty_and_says_so(
    directory: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    await _store(EXAMPLES)
    (directory / METADATA).write_bytes(b"")
    files = _files(directory)

    store = _opened()

    assert await store.search_similar("How many sales rows") == []
    [warning] = _warnings(warnings_logged)
    assert "starts empty" in warning
    assert "paid with OpenAI" in warning
    assert _files(directory) == files


# ── Files that cannot be opened now ───────────────────────────────────────


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs a file the tests cannot read")
@pytest.mark.parametrize("name", [INDEX, METADATA, OLD_METADATA])
@pytest.mark.asyncio
async def test_a_file_that_cannot_be_opened_is_an_error_and_stays(
    directory: Path, warnings_logged: pytest.LogCaptureFixture, name: str
) -> None:
    store = await _store(EXAMPLES)
    if name == OLD_METADATA:
        _write_examples_as_0_2_6(directory, store)
    files = _files(directory)
    (directory / name).chmod(0)
    try:
        with pytest.raises(PermissionError, match=name):
            await _store([REVENUE])
    finally:
        (directory / name).chmod(0o644)

    assert _files(directory) == files
    embeddings = CountingEmbeddings()
    store = await _store([REVENUE], embeddings)
    assert [len(texts) for texts in embeddings.calls] == [1]
    assert _warnings(warnings_logged) == []
    await _assert_each_question_finds_its_sql(store, [*EXAMPLES, REVENUE])


@pytest.mark.asyncio
async def test_an_error_of_the_disk_while_the_vectors_are_read_is_raised(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _store(EXAMPLES)
    files = _files(directory)
    open_file = Path.open

    class FailingRead(io.BytesIO):
        def read(self, _size: int | None = -1) -> bytes:
            raise OSError(5, "Input/output error")

    def failing(path: Path, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return FailingRead() if path.name == INDEX else open_file(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", failing)
        with pytest.raises(OSError, match="Input/output error"):
            _opened()

    assert _files(directory) == files


@pytest.mark.parametrize("name", [INDEX, METADATA])
@pytest.mark.asyncio
async def test_an_error_that_passes_is_not_an_error(
    directory: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    # As of a network disk, for a file that another machine has just replaced
    await _store(EXAMPLES)
    open_file, errors = Path.open, [OSError(70, "Stale file handle")]

    def failing_once(path: Path, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if path.name == name and errors:
            raise errors.pop()
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", failing_once)

    await _assert_each_question_finds_its_sql(_opened(), EXAMPLES)
    assert errors == []


@pytest.mark.asyncio
async def test_an_index_of_another_dimension_is_still_an_error(directory: Path) -> None:
    class Larger(CountingEmbeddings):
        DIMENSION = 48

    await _store(EXAMPLES)
    files = _files(directory)

    with pytest.raises(SchemaException, match=r"Index has 32 dims but provider produces 48.*cache clear --embeddings"):
        _opened(Larger())
    assert _files(directory) == files


# ── Saves ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("failing", ["metadata", "index"])
@pytest.mark.asyncio
async def test_a_save_that_fails_leaves_the_old_files_and_the_new_examples_in_use(
    directory: Path, warnings_logged: pytest.LogCaptureFixture, failing: str
) -> None:
    await _store(EXAMPLES)
    files = _files(directory)
    fsync, synced = os.fsync, []

    def disk_full(descriptor: int) -> None:
        synced.append(descriptor)
        if len(synced) == ["metadata", "index"].index(failing) + 1:
            raise OSError(28, "No space left on device")
        fsync(descriptor)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "fsync", disk_full)
        store = await _store([*EXAMPLES, REVENUE])

    [warning] = _warnings(warnings_logged)
    assert "Examples not saved" in warning
    assert "No space left on device" in warning
    assert _files(directory) == files
    await _assert_each_question_finds_its_sql(store, [*EXAMPLES, REVENUE])
    await _assert_each_question_finds_its_sql(_opened(), EXAMPLES)


@pytest.mark.parametrize("next_start", ["at once", "an hour later"])
@pytest.mark.asyncio
async def test_a_save_stopped_between_its_two_replacements_is_used(
    directory: Path, warnings_logged: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, next_start: str
) -> None:
    await _store(EXAMPLES)
    replace = os.replace

    def killed_before_the_index(source: Any, target: Any) -> None:  # noqa: ANN401
        if Path(target).name == INDEX:
            raise OSError("killed")
        replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", killed_before_the_index)
        await _store([*EXAMPLES, REVENUE])
    assert sorted(_files(directory)) == [INDEX, f"{INDEX}.tmp", METADATA]
    if next_start == "an hour later":
        _an_hour_old(directory / f"{INDEX}.tmp")
    other_saves = []

    def another_save_begins(source: Any, target: Any) -> None:  # noqa: ANN401
        try:
            os.close(storage.create_temporary_file(directory / f"{METADATA}.tmp"))
        except storage.SaveInProgressError:
            other_saves.append("refused")
        replace(source, target)

    monkeypatch.setattr(os, "replace", another_save_begins)
    warnings_logged.clear()
    embeddings = CountingEmbeddings()
    store = await _store([*EXAMPLES, REVENUE], embeddings)

    assert embeddings.calls == []
    assert _warnings(warnings_logged) == []
    await _assert_each_question_finds_its_sql(store, [*EXAMPLES, REVENUE])
    if next_start == "an hour later":
        # That start has finished the save, while no other could begin
        assert other_saves == ["refused"]
        monkeypatch.setattr(os, "replace", replace)
        assert sorted(_files(directory)) == [INDEX, METADATA]
        await store.add_examples([PRICES])
        await _assert_each_question_finds_its_sql(_opened(), [*EXAMPLES, REVENUE, PRICES])


@pytest.mark.asyncio
async def test_a_crash_before_the_first_index_is_saved_is_found(
    directory: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    await _store(EXAMPLES)
    (directory / INDEX).unlink()

    warning = await _assert_built_again(directory, EXAMPLES, warnings_logged)

    assert f"{INDEX} is missing. {METADATA} is whole: it holds every question and SQL (5)" in warning


@pytest.mark.asyncio
async def test_a_save_over_whole_files_moves_none_aside_and_a_later_damage_takes_the_place(directory: Path) -> None:
    await _store(EXAMPLES)
    for damage in (b"", b"other damage"):
        (directory / METADATA).write_bytes(damage)
        store = await _store(EXAMPLES)
        aside = {name: content for name, content in _files(directory).items() if name.endswith(DAMAGED)}
        assert aside[METADATA + DAMAGED] == damage
        await store.add_examples([REVENUE])
        assert aside.items() <= _files(directory).items()


@pytest.mark.parametrize("other_saves", ["before this save", "once this save has begun"])
@pytest.mark.asyncio
async def test_files_that_another_process_saved_since_are_not_moved_aside(
    directory: Path, monkeypatch: pytest.MonkeyPatch, other_saves: str
) -> None:
    # Two workers that start together find the same damaged files, and both save
    await _store(EXAMPLES)
    (directory / INDEX).write_bytes(b"")
    metadata = (directory / METADATA).read_bytes()
    first, second = _opened(), _opened()
    # The lock of one process does not hold between two processes
    monkeypatch.setattr(example_store, "_SAVE_LOCK", contextlib.nullcontext())
    create = storage.create_temporary_file

    def first_saves(temporary: Path | None = None) -> int | None:
        monkeypatch.setattr(storage, "create_temporary_file", create)
        process = threading.Thread(target=lambda: asyncio.run(first.add_examples([PRICES])))
        process.start()
        process.join()
        return temporary and create(temporary)

    if other_saves == "before this save":
        first_saves()
    else:
        monkeypatch.setattr(storage, "create_temporary_file", first_saves)
    await second.add_examples([REVENUE])

    aside = {name: content for name, content in _files(directory).items() if name.endswith(DAMAGED)}
    assert aside == {INDEX + DAMAGED: b"", METADATA + DAMAGED: metadata}
    await _assert_each_question_finds_its_sql(_opened(), [REVENUE])


@pytest.mark.asyncio
async def test_files_damaged_after_the_start_are_kept_too(directory: Path) -> None:
    store = await _store(EXAMPLES)
    (directory / INDEX).write_bytes(b"")

    await store.add_examples([REVENUE])

    assert _files(directory)[INDEX + DAMAGED] == b""
    await _assert_each_question_finds_its_sql(_opened(), [*EXAMPLES, REVENUE])


@pytest.mark.asyncio
async def test_a_save_that_fails_moves_no_file_aside_and_the_next_one_does(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _store(EXAMPLES)
    (directory / METADATA).write_bytes(b"cut")
    files = _files(directory)

    def disk_full(_descriptor: int) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", disk_full)
        store = await _store(EXAMPLES)
    assert _files(directory) == files

    await store.add_examples([REVENUE])
    assert _files(directory)[METADATA + DAMAGED] == b"cut"
    await _assert_each_question_finds_its_sql(_opened(), [*EXAMPLES, REVENUE])


@pytest.mark.asyncio
async def test_a_save_that_another_process_blocks_is_skipped_with_a_warning(
    directory: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    await _store(EXAMPLES)
    in_progress = directory / f"{METADATA}.tmp"
    in_progress.write_bytes(b"another save")

    store = await _store([*EXAMPLES, REVENUE])

    [warning] = _warnings(warnings_logged)
    assert "Examples not saved" in warning
    assert in_progress.read_bytes() == b"another save"
    await _assert_each_question_finds_its_sql(store, [*EXAMPLES, REVENUE])
    await _assert_each_question_finds_its_sql(_opened(), EXAMPLES)


@pytest.mark.asyncio
async def test_two_processes_saving_at_once_leave_the_files_of_one(
    monkeypatch: pytest.MonkeyPatch, warnings_logged: pytest.LogCaptureFixture
) -> None:
    await _store(EXAMPLES)
    other = _opened()
    # The lock of one process does not hold between two processes
    monkeypatch.setattr(example_store, "_SAVE_LOCK", contextlib.nullcontext())
    fsync = os.fsync

    def other_process_saves_meanwhile(descriptor: int) -> None:
        monkeypatch.setattr(os, "fsync", fsync)
        process = threading.Thread(target=lambda: asyncio.run(other.add_examples([PRICES])))
        process.start()
        process.join()
        fsync(descriptor)

    monkeypatch.setattr(os, "fsync", other_process_saves_meanwhile)
    await _store([*EXAMPLES, REVENUE])

    assert ["Examples not saved" in warning for warning in _warnings(warnings_logged)] == [True]
    # The one that was skipped is embedded by the next connect() that has it
    embeddings = CountingEmbeddings()
    store = await _store([*EXAMPLES, REVENUE, PRICES], embeddings)
    assert [len(texts) for texts in embeddings.calls] == [1]
    await _assert_each_question_finds_its_sql(store, [*EXAMPLES, REVENUE, PRICES])


@pytest.mark.parametrize("replacements", [1, 2])
@pytest.mark.parametrize("name", [OLD_METADATA, METADATA, INDEX, f"{INDEX}.tmp"])
@pytest.mark.asyncio
async def test_a_start_while_other_processes_save_finds_their_examples(
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    warnings_logged: pytest.LogCaptureFixture,
    name: str,
    replacements: int,
) -> None:
    # Six saves of one example more, and what is on disk after each of their replacements
    examples = [_example(topic) for topic in TOPICS]
    saved = []
    for count in range(4, 11):
        await _store(examples[:count])
        saved.append(_files(directory))
    steps = []
    for before, after in itertools.pairwise(saved):
        steps += [{METADATA: after[METADATA], INDEX: before[INDEX], f"{INDEX}.tmp": after[INDEX]}, after]
    _put(directory, saved[0])
    open_file = Path.open

    def after_a_replacement(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        # Just before this start opens one of the files, each time, the others replace one or two
        if path.name == name and "r" in mode and steps:
            for _ in range(replacements):
                _put(directory, steps.pop(0))
        return open_file(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", after_a_replacement)
    store = _opened()

    assert _warnings(warnings_logged) == []
    assert store.index.ntotal >= len(examples[:4])
    await _assert_each_question_finds_its_sql(store, examples[: store.index.ntotal])


@pytest.mark.asyncio
async def test_metadata_converted_from_0_2_6_is_not_used_with_other_vectors(
    directory: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    # The file of 0.2.6 has no fingerprint, so only the number of its examples is checked
    _write_examples_as_0_2_6(directory, await _store([*EXAMPLES, REVENUE]))
    _opened()
    metadata = (directory / METADATA).read_bytes()
    await _opened().clear()
    await _store([*EXAMPLES, PRICES])
    (directory / METADATA).write_bytes(metadata)

    await _assert_built_again(directory, [*EXAMPLES, PRICES], warnings_logged)


@pytest.mark.asyncio
async def test_a_stopped_save_is_finished_before_the_next_save_of_an_open_store(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No start came after the stopped save, whose vectors have only their temporary name: a
    # save of a store that was open already took that file for rubbish, and then failed
    open_already = await _store(EXAMPLES)
    replace = os.replace

    def killed_before_the_index(source: Any, target: Any) -> None:  # noqa: ANN401
        if Path(target).name == INDEX:
            raise OSError("killed")
        replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", killed_before_the_index)
        await _store([*EXAMPLES, REVENUE])
    _an_hour_old(directory / f"{INDEX}.tmp")

    def disk_full(*_args: Any) -> None:  # noqa: ANN401
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(_index_files.faiss, "write_index", disk_full)
        await open_already.add_examples([PRICES])

    embeddings = CountingEmbeddings()
    store = await _store([*EXAMPLES, REVENUE], embeddings)
    assert embeddings.calls == []
    await _assert_each_question_finds_its_sql(store, [*EXAMPLES, REVENUE])


# ── The temporary files of an interrupted save ────────────────────────────


@pytest.mark.asyncio
async def test_temporary_files_of_an_interrupted_save_are_removed(directory: Path) -> None:
    await _store(EXAMPLES)
    names = [f"{OLD_METADATA}.tmp", f"{INDEX}.tmp", f"{METADATA}.tmp"]
    _put(directory, _files(directory) | dict.fromkeys(names, b"x") | {names[1]: _files(directory)[INDEX]})

    # A recent one may be the save of another process: nothing is removed before the first
    # one it creates is old, and then only the old ones
    _an_hour_old(directory / names[0])
    _opened()
    assert sorted(_files(directory)) == sorted([INDEX, METADATA, *names])
    _an_hour_old(directory / names[2])
    _opened()
    assert sorted(_files(directory)) == sorted([INDEX, METADATA, names[1]])
    _an_hour_old(directory / names[1])
    _opened()
    assert sorted(_files(directory)) == [INDEX, METADATA]


@pytest.mark.skipif(sys.platform == "win32", reason="a file is not locked there")
@pytest.mark.parametrize("other_comes", ["before this one looks", "before this one deletes"])
def test_of_two_processes_that_find_a_file_left_by_a_crash_one_replaces_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other_comes: str
) -> None:
    temporary = tmp_path / f"{METADATA}.tmp"
    temporary.write_bytes(b"x")
    _an_hour_old(temporary)
    fcntl, unlink = storage.fcntl, Path.unlink
    lock = fcntl.flock
    others = []

    def other_process_replaces_it(file: Any, operation: int) -> None:  # noqa: ANN401
        monkeypatch.setattr(fcntl, "flock", lock)
        others.append(os.fstat(storage.create_temporary_file(temporary)))
        lock(file, operation)

    def other_process_has_to_wait(path: Path, *, missing_ok: bool = False) -> None:
        with path.open("rb") as file, pytest.raises(BlockingIOError):
            lock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        unlink(path, missing_ok=missing_ok)

    if other_comes == "before this one looks":
        monkeypatch.setattr(fcntl, "flock", other_process_replaces_it)
        with pytest.raises(storage.SaveInProgressError):
            storage.create_temporary_file(temporary)
    else:
        monkeypatch.setattr(Path, "unlink", other_process_has_to_wait)
        others.append(os.fstat(storage.create_temporary_file(temporary)))

    assert os.path.samestat(temporary.stat(), others[0])


async def _cleared_by_the_store() -> None:
    await _opened().clear()


async def _cleared_by_the_command() -> None:
    result = CliRunner().invoke(cli, ["cache", "clear", "--embeddings", "--database-url", URL])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("clear", [_cleared_by_the_store, _cleared_by_the_command])
@pytest.mark.asyncio
async def test_clearing_deletes_the_temporary_files_and_those_moved_aside(
    directory: Path, clear: Callable[[], Any]
) -> None:
    await _store(EXAMPLES)
    for name in (f"{INDEX}.tmp", f"{METADATA}.tmp", *(name + DAMAGED for name in (INDEX, METADATA, OLD_METADATA))):
        (directory / name).write_bytes(b"x")
    info = CliRunner().invoke(cli, ["cache", "info"])
    assert all(name in info.output for name in _files(directory))

    await clear()

    assert not directory.exists() or _files(directory) == {}


# ── Adding examples ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_examples_whose_embedding_failed_are_added_by_a_retry(directory: Path) -> None:
    embeddings = FailingOnBatches()
    store = _opened(embeddings)
    with pytest.raises(RuntimeError, match="provider down"):
        await store.add_examples(EXAMPLES)
    assert store.get_stats()["total_examples"] == store.index.ntotal == 0
    assert _files(directory) == {}

    store.embedding_provider = CountingEmbeddings()
    await store.add_examples(EXAMPLES)

    await _assert_each_question_finds_its_sql(store, EXAMPLES)
    await _assert_each_question_finds_its_sql(_opened(), EXAMPLES)


@pytest.mark.asyncio
async def test_fewer_vectors_than_examples_add_none() -> None:
    class OneVector(CountingEmbeddings):
        async def encode(self, texts: list[str]) -> np.ndarray:
            return (await super().encode(texts))[:1]

    store = _opened(OneVector())

    with pytest.raises(ValueError, match="1 vectors for 5 examples"):
        await store.add_examples(EXAMPLES)
    assert store.get_stats()["total_examples"] == store.index.ntotal == 0


@pytest.mark.asyncio
async def test_an_example_given_twice_is_added_once() -> None:
    embeddings = CountingEmbeddings()

    store = await _store([EXAMPLES[0], EXAMPLES[1], {**EXAMPLES[0], "metadata": {"intent": "count"}}], embeddings)

    assert [len(texts) for texts in embeddings.calls] == [2]
    assert store.id_to_example[0]["example"]["metadata"] == {"tables": ["sales"]}  # the first one
    await _assert_each_question_finds_its_sql(store, EXAMPLES[:2])


@pytest.mark.asyncio
async def test_examples_added_at_the_same_time_keep_their_own_vectors() -> None:
    class SlowForMany(CountingEmbeddings):
        async def encode(self, texts: list[str]) -> np.ndarray:
            # The call that starts first ends last
            await asyncio.sleep(0.01 * len(texts))
            return await super().encode(texts)

    store = _opened(SlowForMany())

    await asyncio.gather(store.add_examples(EXAMPLES), store.add_examples([PRICES, EXAMPLES[2]]))

    await _assert_each_question_finds_its_sql(store, [PRICES, *EXAMPLES])


# ── connect() ─────────────────────────────────────────────────────────────


@pytest.mark.integration
@pytest.mark.parametrize("damaged", [INDEX, METADATA])
@pytest.mark.asyncio
async def test_connect_goes_on_with_the_examples_it_is_given(
    postgres_available: str, isolated_caches: Path, warnings_logged: pytest.LogCaptureFixture, damaged: str
) -> None:
    async def connected() -> Any:  # noqa: ANN401
        return await nlp2sql.connect(
            postgres_available,
            provider=nlp2sql.ProviderConfig(provider="openai", api_key="not-used"),
            embedding_provider=CountingEmbeddings(),
            examples=EXAMPLES,
        )

    await connected()
    [path] = isolated_caches.rglob(damaged)
    path.write_bytes(b"")

    client = await connected()

    assert ["Example index files not used" in warning for warning in _warnings(warnings_logged)] == [True]
    await _assert_each_question_finds_its_sql(client._service.example_store, EXAMPLES)
