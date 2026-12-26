"""The content of the cache files: JSON that keeps types, and the plain values of old pickle files."""

import ast
import contextlib
import copyreg
import enum
import os
import pickle
import pickletools
import tracemalloc
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import nlp2sql
from nlp2sql.utils.cache_files import (
    UnreadObject,
    as_saved,
    from_json,
    keep_as_json,
    read_json,
    read_old_metadata,
    to_json,
)
from nlp2sql.utils.storage import replace_files

# What the objects below did when they were built
BUILT: list[str] = []


def build(*_args: object) -> None:
    BUILT.append("called")


class Built:
    """Says so when it is made, and when it is given a state or items."""

    def __new__(cls, *_args: object, **_kwargs: object) -> "Built":
        BUILT.append("made")
        return object.__new__(cls)

    def __setstate__(self, state: object) -> None:
        BUILT.append("state")

    def __setitem__(self, key: object, value: object) -> None:
        BUILT.append("item")

    def append(self, item: object) -> None:
        BUILT.append("item")

    extend = add = append


class Channel(enum.Enum):
    WEB = "web"


class Region(enum.StrEnum):
    NORTH = "north"


@pytest.fixture(autouse=True)
def nothing_built() -> Iterator[None]:
    BUILT.clear()
    yield
    BUILT.clear()


# ── JSON ──────────────────────────────────────────────────────────────────

VALUES = [
    None,
    True,
    3,
    2**70,
    0.1,
    "café \ud800 \x00",
    [1, [2, {"a": None}]],
    {"b": 1, "a": 2},
    {0: "zero", 1: {"one": 1}},
    {"1": "text", 1: "number", (1, 2): "pair", None: "none"},
    {"__type__": "date", "value": "not a date"},
    datetime(2026, 12, 24, 10, 30, 0, 123456),
    datetime(2026, 12, 24, 10, 30, tzinfo=timezone(timedelta(hours=-3))),
    date(2026, 12, 24),
    time(10, 30, 0, 5),
    timedelta(days=-2, seconds=5, microseconds=7),
    Decimal("10.20"),
    b"\x00\xff caf\xc3\xa9",
    ("a", ("b", [1])),
    {"x", "y"},
    frozenset({("a", 1)}),
]


@pytest.mark.parametrize("value", VALUES, ids=repr)
def test_a_value_read_back_is_equal_and_of_the_same_type(value: object, tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    path.write_bytes(to_json({"value": [value]}))

    [read] = read_json(path)["value"]

    assert read == value
    assert type(read) is type(value)


def test_a_dictionary_keeps_its_order() -> None:
    assert list(from_json(to_json({"b": 1, "a": 2}))) == ["b", "a"]
    assert list(from_json(to_json({2: "b", 1: "a"}))) == [2, 1]


def test_numpy_numbers_and_enums_are_read_back_as_plain_values() -> None:
    read = from_json(to_json([np.int64(5), np.float32(0.5), np.bool_(True), Region.NORTH, Channel.WEB]))

    assert read == [5, 0.5, True, "north", "web"]
    assert [type(value) for value in read] == [int, float, bool, str, str]


def test_a_type_that_cannot_be_kept_is_an_error_or_its_text() -> None:
    with pytest.raises(TypeError, match="complex cannot be written"):
        to_json({"value": 1j})

    as_text: set[str] = set()
    content = to_json({"value": 1j, "paths": [Path("a/b")]}, as_text)

    assert from_json(content) == {"value": "1j", "paths": [str(Path("a/b"))]}
    assert as_text == {"complex", type(Path("a/b")).__name__}


def test_values_as_saved_are_the_ones_read_back() -> None:
    itself: dict[str, Any] = {"team": "sales"}
    itself["parent"] = itself
    deep: list[Any] = []
    for _ in range(1500):
        deep = [deep]
    values = {"kept": date(2026, 1, 1), Path("a"): Path("b"), "itself": itself, "deep": deep, "last": (1, {2})}

    as_text: set[str] = set()
    saved = as_saved(values, as_text)

    assert saved == {"kept": date(2026, 1, 1), "a": "b", "itself": "", "deep": "", "last": (1, {2})}
    assert from_json(to_json(saved)) == saved
    assert as_text == {
        type(Path("a")).__name__,
        "dict that contains itself or is nested too deeply",
        "list that contains itself or is nested too deeply",
    }


# ── Pickle files of older versions ────────────────────────────────────────


# Every type that a pickle file has an opcode for, small and large, and what the TF-IDF of the schema index is made of
PLAIN = {
    "id_to_schema": {0: {"key": "postgres:table:café", "nullable": None, "text": "x" * 70_000}},
    "numbers": (True, False, 3, 300, 70_000, 2**70, 2**3000, 0.5),
    "sets": [{"a"}, frozenset({"b"}), set(), ()],
    "bytes": [b"a", b"b" * 70_000],
}


# The default one of Python 3.8 to 3.13, and that of Python 3.14
@pytest.mark.parametrize("protocol", [4, 5])
def test_plain_values_of_an_old_file_are_read_and_its_arrays_are_not(protocol: int, tmp_path: Path) -> None:
    arrays = {"tfidf_matrix": np.arange(10.0), "large": np.arange(20_000.0)}
    path = tmp_path / "old.pkl"
    path.write_bytes(pickle.dumps({**PLAIN, **arrays}, protocol=protocol))

    read = read_old_metadata(path)

    assert {type(read.pop(name)) for name in arrays} == {UnreadObject}
    assert read == PLAIN


def _text(value: str) -> bytes:
    return b"\x8c" + bytes([len(value)]) + value.encode()


def _named(name: str) -> bytes:
    return _text(__name__) + _text(name) + b"\x93"


ONE, TWO = b"K\x01", b"K\x02"
MADE = _named("Built") + b")\x81"
OBJECTS = {
    "REDUCE": _named("build") + b")R.",
    "NEWOBJ": MADE + b".",
    "NEWOBJ_EX": _named("Built") + b")}\x92.",
    "BUILD": MADE + b"}b.",
    "APPEND": MADE + ONE + b"a.",
    "APPENDS": MADE + b"(" + ONE + TWO + b"e.",
    "SETITEM": MADE + ONE + TWO + b"s.",
    "SETITEMS": MADE + b"(" + ONE + TWO + b"u.",
    "ADDITEMS": MADE + b"(" + ONE + b"\x90.",
}


@pytest.mark.parametrize("opcode", OBJECTS)
def test_an_object_named_in_an_old_file_is_not_built(opcode: str, tmp_path: Path) -> None:
    pickle.loads(OBJECTS[opcode])  # noqa: S301 - the objects of this module, to see that they are built
    assert BUILT
    BUILT.clear()
    path = tmp_path / "old.pkl"
    path.write_bytes(OBJECTS[opcode])

    read = read_old_metadata(path)

    assert BUILT == []
    assert type(read) is UnreadObject
    assert str(read) == ""


def test_a_class_or_a_function_in_an_old_file_is_empty_text_too(tmp_path: Path) -> None:
    path = tmp_path / "old.pkl"
    path.write_bytes(pickle.dumps({"type": Built, "function": build, Channel: "key"}))

    read = read_old_metadata(path)

    assert from_json(to_json(read, set())) == {"type": "", "function": "", "": "key"}


NAME = __name__.encode() + b"\nBuilt\n"
NOT_WRITTEN = {
    "INT": b"I1\n.",
    "LONG": b"L1L\n.",
    "STRING": b"S'a'\n.",
    "BINSTRING": b"T\x01\x00\x00\x00a.",
    "SHORT_BINSTRING": b"U\x01a.",
    "UNICODE": b"Va\n.",
    "FLOAT": b"F1.0\n.",
    "GET": ONE + b"\x94g0\n.",
    "PUT": ONE + b"p0\n.",
    "BINPUT": ONE + b"q\x00.",
    "LONG_BINPUT": ONE + b"r\x00\x00\x00\x00.",
    "DUP": ONE + b"2.",
    "DICT": b"(d.",
    "LIST": b"(l.",
    "GLOBAL": b"c" + NAME + b".",
    "INST": b"(i" + NAME + b".",
    "OBJ": b"(" + _named("Built") + b"o.",
    "PERSID": b"Pname\n.",
    "BINPERSID": _text("name") + b"Q.",
    "EXT1": b"\x82\xf0.",
    "EXT2": b"\x83\xf0\x01.",
    "EXT4": b"\x84\xf0\x01\x02\x00.",
    "NEXT_BUFFER": b"\x97.",
    "READONLY_BUFFER": b"C\x01a\x98.",
}


@pytest.fixture
def extension_codes() -> Iterator[None]:
    """The codes of the extension opcodes above, registered by a program and read once."""
    codes = {0xF0: "EXT1", 0x1F0: "EXT2", 0x201F0: "EXT4"}
    for code, opcode in codes.items():
        copyreg.add_extension(__name__, opcode, code)
    yield
    for code, opcode in codes.items():
        copyreg.remove_extension(__name__, opcode, code)


@pytest.mark.usefixtures("extension_codes")
@pytest.mark.parametrize("opcode", NOT_WRITTEN)
def test_an_opcode_that_no_version_wrote_is_an_error(opcode: str, tmp_path: Path) -> None:
    path = tmp_path / "old.pkl"
    path.write_bytes(NOT_WRITTEN[opcode])

    with pytest.raises(pickle.UnpicklingError, match="no version of nlp2sql wrote"):
        read_old_metadata(path)
    assert BUILT == []


def test_each_opcode_is_read_or_an_error() -> None:
    read = set()
    for protocol in (4, 5):
        # Tuples that contain themselves, of up to three values and of more
        first, second = [], []
        first.append((first, 1))
        second.append((second, 1, 2, 3))
        values = [PLAIN, np.arange(3), Built(), date(2026, 1, 1), *first, *second]
        read |= {opcode.name for opcode, *_ in pickletools.genops(pickle.dumps(values, protocol=protocol))}

    # Those of texts and bytes above 4 GB, of a memo above 255 entries and of a constructor with keyword arguments
    rest = {"BINUNICODE8", "BINBYTES8", "LONG_BINGET", "NEWOBJ_EX"}
    assert read.isdisjoint(NOT_WRITTEN)
    assert read | rest | set(NOT_WRITTEN) == {opcode.name for opcode in pickletools.opcodes}


@pytest.mark.parametrize("opcode", [b"\x96", b"\x8e", b"\x8d", b"\x95"], ids=["bytearray", "bytes", "text", "frame"])
def test_an_old_file_takes_no_more_memory_than_its_size(opcode: bytes, tmp_path: Path) -> None:
    # It ends before the 64 MB that it gives as the size of its value
    path = tmp_path / "old.pkl"
    path.write_bytes(b"\x80\x05" + opcode + (64 << 20).to_bytes(8, "little") + b"N.")

    tracemalloc.start()
    try:
        with contextlib.suppress(EOFError):
            read_old_metadata(path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 1 << 20


@pytest.mark.parametrize(
    "content",
    [
        _named("Built") + b"}b.",
        _named("Built") + b"N}(" + _text("append") + ONE + b"u\x86b.",
        _named("Built") + ONE + b"a.",
        _named("Built") + ONE + TWO + b"s.",
    ],
    ids=["state", "attributes", "item", "key"],
)
def test_the_class_that_stands_for_objects_does_not_change(content: bytes, tmp_path: Path) -> None:
    before = dict(vars(UnreadObject))
    path = tmp_path / "old.pkl"
    path.write_bytes(content)

    with contextlib.suppress(TypeError):
        assert read_old_metadata(path) is UnreadObject

    assert dict(vars(UnreadObject)) == before


def test_only_one_module_reads_pickle_files_and_never_with_the_normal_reader() -> None:
    package = Path(nlp2sql.__file__).parent
    importing = []
    for path in package.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [alias.name for alias in node.names] if isinstance(node, (ast.Import, ast.ImportFrom)) else []
            if "pickle" in names or getattr(node, "module", None) == "pickle":
                importing.append(path.relative_to(package).as_posix())
    assert importing == ["utils/cache_files.py"]

    used = {
        node.attr
        for node in ast.walk(ast.parse((package / "utils/cache_files.py").read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "pickle"
    }
    assert used == {"_Unpickler", "UnpicklingError"}


# ── An old file replaced by a JSON one ────────────────────────────────────


def _old_file(tmp_path: Path, metadata: dict[str, Any]) -> tuple[Path, Path, Path]:
    old = tmp_path / "metadata.pkl"
    old.write_bytes(pickle.dumps(metadata))
    return old, tmp_path / "metadata.json", tmp_path / "index.faiss"


def test_an_old_file_is_replaced_by_json(tmp_path: Path) -> None:
    old, new, index = _old_file(tmp_path, {"id_to_example": {0: {"key": "a", "added": date(2026, 1, 1)}}, "next_id": 1})

    metadata, not_kept = keep_as_json(read_old_metadata(old), old, new, index)

    # A date is an object to pickle, and is not read
    assert metadata == {"id_to_example": {0: {"key": "a", "added": ""}}, "next_id": 1}
    assert not_kept == {"UnreadObject"}
    assert read_json(new) == metadata
    assert [path.name for path in tmp_path.iterdir()] == ["metadata.json"]


def test_an_old_file_stays_when_the_new_one_cannot_be_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old, new, index = _old_file(tmp_path, {"next_id": 1})
    content = old.read_bytes()

    def disk_full(_descriptor: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("os.fsync", disk_full)
    metadata, _ = keep_as_json({"next_id": 1}, old, new, index)

    assert metadata == {"next_id": 1}
    assert old.read_bytes() == content
    assert [path.name for path in tmp_path.iterdir()] == ["metadata.pkl"]


def test_an_old_file_that_another_process_replaced_is_not_written_again(tmp_path: Path) -> None:
    old, new, index = _old_file(tmp_path, {"next_id": 1})
    read = read_old_metadata(old)
    # Another process read the same file, saved it as JSON and then a newer index
    old.unlink()
    new.write_bytes(to_json({"next_id": 2}))

    metadata, _ = keep_as_json(read, old, new, index)

    assert metadata == {"next_id": 1}
    assert read_json(new) == {"next_id": 2}
    assert [path.name for path in tmp_path.iterdir()] == ["metadata.json"]


def test_an_old_file_is_not_written_over_the_metadata_of_a_save_in_progress(tmp_path: Path) -> None:
    old, new, index = _old_file(tmp_path, {"next_id": 1})
    index.write_bytes(b"1")
    converted = []

    def converted_by_another_process() -> None:
        # The new metadata is in place, and the old file and the old vectors still are
        converted.append(old.exists())
        keep_as_json(read_old_metadata(old), old, new, index)

    replace = os.replace

    def then_converted(source: Path, target: Path) -> None:
        replace(source, target)
        if target == new and not converted:
            converted_by_another_process()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "replace", then_converted)
        replace_files(
            [(new, lambda f: f.write(to_json({"next_id": 2}))), (old, None), (index, lambda f: f.write(b"2"))]
        )

    assert converted == [True]
    assert (read_json(new), index.read_bytes()) == ({"next_id": 2}, b"2")
    assert sorted(path.name for path in tmp_path.iterdir()) == ["index.faiss", "metadata.json"]


def test_a_replaced_file_is_deleted_at_its_place_in_the_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, old, last = (tmp_path / name for name in ("first", "old", "last"))
    old.write_text("old")
    replace, order = os.replace, []

    def noting(source: Path, target: Path) -> None:
        order.append((target.name, old.exists()))
        replace(source, target)

    monkeypatch.setattr(os, "replace", noting)
    replace_files([(first, lambda f: f.write(b"1")), (old, None), (last, lambda f: f.write(b"2"))])

    assert order == [("first", True), ("last", False)]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["first", "last"]


def test_no_file_is_deleted_when_a_write_fails(tmp_path: Path) -> None:
    first, old = tmp_path / "first", tmp_path / "old"
    old.write_text("old")

    def failing(_file: object) -> None:
        raise OSError(28, "No space left on device")

    with pytest.raises(OSError, match="No space"):
        replace_files([(old, None), (first, failing)])

    assert [path.name for path in tmp_path.iterdir()] == ["old"]
