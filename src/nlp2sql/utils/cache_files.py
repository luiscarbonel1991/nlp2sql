"""The content of the cache files: JSON, and the pickle files that 0.2.6 and earlier wrote.

to_json() writes the types that database drivers and few-shot examples hold and JSON lacks
(dates, decimals, tuples, dictionaries with integer keys) under their name, so read_json()
gives back equal objects. read_old_metadata() reads the plain values of an old pickle file
and builds none of the objects it names, and keep_as_json() replaces that file with a JSON
one, so the vectors saved next to it are used without being embedded again.
"""

import json
import pickle
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO, NoReturn

import numpy as np

from .logger import get_logger
from .storage import SaveInProgressError, replace_files, temporary_file

logger = get_logger(__name__)

# The key that marks an object standing for a type JSON lacks: {"__type__": "date", "value": "2026-12-24"}
_TYPE = "__type__"

# name: (type, the value to write for it, the type from that value). datetime comes before
# date, its base class
_TYPES: dict[str, tuple[type, Callable[[Any], Any], Callable[[Any], Any]]] = {
    "datetime": (datetime, datetime.isoformat, datetime.fromisoformat),
    "date": (date, date.isoformat, date.fromisoformat),
    "time": (time, time.isoformat, time.fromisoformat),
    "timedelta": (timedelta, lambda v: [v.days, v.seconds, v.microseconds], lambda v: timedelta(*v)),
    "decimal": (Decimal, str, Decimal),
    "bytes": (bytes, lambda v: v.decode("latin-1"), lambda v: v.encode("latin-1")),
    "tuple": (tuple, list, tuple),
    "set": (set, list, set),
    "frozenset": (frozenset, list, frozenset),
    # One with a key that is not text, or that is _TYPE
    "dict": (dict, lambda v: [list(item) for item in v.items()], dict),
}


def to_json(data: object, as_text: set[str] | None = None) -> bytes:
    """``data`` as JSON, which read_json() reads back as equal objects (an Enum as its value).

    A value of a type that cannot be kept raises TypeError, or, with ``as_text``, is written
    as its text, and the name of its type is added there.
    """
    return json.dumps(_plain(data, as_text)).encode()


def _plain(value: Any, as_text: set[str] | None) -> Any:  # noqa: ANN401, PLR0911 - any value, and its JSON
    if value is None or isinstance(value, (str, int, float)):
        return value
    if isinstance(value, list):
        return [_plain(item, as_text) for item in value]
    if isinstance(value, dict) and _TYPE not in value and all(isinstance(key, str) for key in value):
        return {key: _plain(item, as_text) for key, item in value.items()}
    for name, (value_type, write, _) in _TYPES.items():
        if isinstance(value, value_type):
            return {_TYPE: name, "value": _plain(write(value), as_text)}
    if isinstance(value, np.generic):
        return _plain(value.item(), as_text)
    if isinstance(value, Enum):
        return _plain(value.value, as_text)
    if as_text is None:
        raise TypeError(f"a value of type {type(value).__name__} cannot be written as JSON")
    as_text.add(type(value).__name__)
    return str(value)


def _typed(data: dict[str, Any]) -> Any:  # noqa: ANN401 - the type is the one the file names
    if _TYPE not in data:
        return data
    _, _, read = _TYPES[data[_TYPE]]
    return read(data["value"])


def from_json(content: bytes) -> Any:  # noqa: ANN401 - what was written
    """What to_json() was given, in equal objects."""
    return json.loads(content, object_hook=_typed)


def read_json(path: Path) -> Any:  # noqa: ANN401 - what was written
    """The content of a file written with to_json()."""
    return from_json(path.read_bytes())


def as_saved(values: dict[Any, Any], as_text: set[str]) -> dict[Any, Any]:
    """``values`` as they are read back once saved, so that a later start finds them equal.

    A value of a type that cannot be kept is its text, as in to_json(), and one that contains
    itself, or is nested too deeply for JSON, is empty text: both are named in ``as_text``.
    """
    saved: dict[Any, Any] = {}
    for key, value in values.items():
        try:
            saved.update(from_json(to_json({key: value}, as_text)))
        except RecursionError:
            as_text.add(f"{type(value).__name__} that contains itself or is nested too deeply")
            saved[key] = ""
    return saved


class _EmptyText(type):
    """The class of UnreadObject: a file may hold a class or a function itself, not only an object of it."""

    def __str__(cls) -> str:
        return ""


class UnreadObject(metaclass=_EmptyText):
    """What read_old_metadata() gives in place of an object: its text is empty.

    It takes what a pickle file does to an object it builds, and does nothing with it.
    """

    __slots__ = ()

    def __new__(cls, *_args: object, **_kwargs: object) -> "UnreadObject":
        return object.__new__(cls)

    def __str__(self) -> str:
        return ""

    def _ignore(self, *_args: object) -> None:
        """Take the state or the items of the object, and keep nothing."""

    __setstate__ = __setitem__ = append = extend = add = _ignore


# The opcodes that no version wrote, in the order of pickletools.opcodes: those that Python only
# writes with protocols below 4 (its default is 4, or 5 from 3.14), or for persistent ids,
# extension codes and buffers kept outside the file
_NOT_WRITTEN = b"ILSTUVFgpqr2dlcioPQ\x82\x83\x84\x97\x98"
_BYTEARRAY8 = 0x96


class _PlainValuesUnpickler(pickle._Unpickler):
    """Reads the plain values of a pickle file, with an UnreadObject for each object it names.

    The unpickler written in Python, not the C one, whose opcodes cannot be chosen. It is
    slower, 2 s for the index of 10,000 tables, once per upgrade.
    """

    def find_class(self, _module: str, _name: str) -> type[UnreadObject]:
        return UnreadObject

    def _load_bytearray8(self) -> None:
        """Add a bytearray as the bytes the file holds of it (the base class first reserves the size the file gives)."""
        self.append(self.read(int.from_bytes(self.read(8), "little")))

    def _refuse(self) -> NoReturn:
        raise pickle.UnpicklingError("it holds an opcode that no version of nlp2sql wrote")

    dispatch = {  # noqa: RUF012 - as in the base class
        **pickle._Unpickler.dispatch,
        _BYTEARRAY8: _load_bytearray8,
        **dict.fromkeys(_NOT_WRITTEN, _refuse),
    }


def read_old_metadata(path: Path) -> Any:  # noqa: ANN401 - whatever plain values the file holds
    """The plain values of a pickle file that 0.2.6 or earlier wrote (see UnreadObject).

    Read from memory, where no value takes more than the file holds, whatever size it gives.
    """
    return _PlainValuesUnpickler(BytesIO(path.read_bytes())).load()


def keep_as_json(
    metadata: dict[str, Any], old_file: Path, new_file: Path, index_file: Path
) -> tuple[dict[str, Any], set[str]]:
    """Write ``metadata``, read from ``old_file``, in ``new_file`` as JSON, and delete ``old_file``.

    Returns the metadata as the next start will read it, and the names of the types that are
    now text. When the files cannot be written (a read-only directory, a full disk, another
    process that is converting them, or saving them with the vectors in ``index_file``), the
    old file stays and is read again at the next start.
    """
    as_text: set[str] = set()
    content = to_json(metadata, as_text)

    def write(f: BinaryIO) -> None:
        # No other save can begin now. One that has begun replaces index_file last, and one
        # that is over has deleted old_file: their metadata stays, with their vectors
        if temporary_file(index_file).exists() or not old_file.exists():
            raise SaveInProgressError(f"another process has replaced {old_file}")
        f.write(content)

    try:
        replace_files([(new_file, write), (old_file, None)])
    except SaveInProgressError as e:
        logger.debug("Cache file of an older version not converted", path=str(old_file), reason=str(e))
    except OSError as e:
        logger.info(
            "Cache file of an older version could not be converted: it is read again at the next start",
            path=str(old_file),
            error=str(e),
        )
    else:
        logger.info("Cache file of an older version converted to JSON", path=str(new_file))
    return from_json(content), as_text
