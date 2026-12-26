"""The two files of an index on disk, its vectors (FAISS) and its metadata (JSON), kept together.

SchemaEmbeddingManager and ExampleStore each have one such pair. An entry of the metadata
says what the vector with its number is, so vectors read with the metadata of another save
would answer with the wrong table or example: files that are damaged, or that were not
saved together, are not used. Files that cannot be opened now are neither: see IndexFiles.read().
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import faiss
import numpy as np

from ..utils.cache_files import keep_as_json, read_json, read_old_metadata, to_json
from ..utils.logger import get_logger
from ..utils.storage import (
    STALE_TEMPORARY_SECONDS,
    SaveInProgressError,
    create_temporary_file,
    delete_stale,
    replace_files,
    temporary_file,
)

logger = get_logger(__name__)

# How often a start reads the files again: each time takes another process that has replaced
# one meanwhile, or an error of the system
_MOST_READS = 20
_MOST_ERRORS = 3


def _vectors_fingerprint(index: Any, rows: int) -> str:  # noqa: ANN401 - a faiss index
    """The number of vectors of ``index`` and a digest of up to ``rows`` of them, evenly spaced.

    Saved with the metadata. At load, a fingerprint that is not the one of the index file
    next to it says the two files were not saved together: another process saved between
    the two, or a crash came between their replacements.
    """
    total = index.ntotal
    digest = hashlib.sha256()
    if total:
        for row in sorted({int(row) for row in np.linspace(0, total - 1, num=min(total, rows))}):
            digest.update(index.reconstruct(row).tobytes())
    return f"{total}:{digest.hexdigest()}"


def _read_vectors(path: Path) -> Any:  # noqa: ANN401 - a faiss index
    """The index of a file, read through Python: faiss gives an error of the disk as the RuntimeError of a cut file."""
    with path.open("rb") as f:
        return faiss.read_index(faiss.PyCallbackIOReader(f.read))


def _version(path: Path) -> tuple[int, int] | None:
    """What tells a file from the one that takes its place, or None when there is none."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_mtime_ns


def _is_stale(temporary: Path) -> bool:
    """Whether there is a temporary file that a crash left: a younger one may be a save in progress."""
    version = _version(temporary)
    return version is not None and time.time() - version[1] / 1e9 > STALE_TEMPORARY_SECONDS


def _moved_aside(path: Path) -> Path:
    """Where write() keeps a file that is not used."""
    return path.with_name(f"{path.name}.damaged")


@dataclass(frozen=True)
class StoredIndex:
    """An index and its metadata, read from files that were saved together."""

    index: Any
    metadata: dict[str, Any]
    # Whether 0.2.6 or earlier wrote the metadata file (see IndexFiles.keep_old())
    old: bool


@dataclass(frozen=True)
class IndexFiles:
    """Where an index is on disk, and how its two files are read and written."""

    directory: Path
    index_name: str
    metadata_name: str
    # The metadata of 0.2.6 and earlier, a pickle file: read once, and replaced by the JSON one
    old_metadata_name: str
    # The key, in the metadata, of the entries by the number of their vector
    entries_key: str
    # What each entry holds, for the message about vectors that are lost
    entry_name: str
    # Vectors hashed in the fingerprint saved with the metadata
    fingerprint_rows: int
    # Saves of one directory write the same temporary files: one save at a time in a process
    # (between processes, the second save of a directory gets a SaveInProgressError)
    save_lock: threading.Lock

    def read(self) -> tuple[StoredIndex | None, str | None]:
        """The index on disk, or None and why its files are not used (None when there is no metadata file).

        Files that are damaged, or that were not saved together, are read again as long as
        another process replaces them meanwhile: only files that stay the same are at fault.

        An OSError, such as a file without read permission or too many open files, says
        nothing about the files, which may be whole. It is raised the third time: one of a
        network disk, for a file that another machine has just replaced, passes.
        """
        problem, errors = None, 0
        for _ in range(_MOST_READS):
            try:
                before = [_version(path) for path in self._paths()]
                stored, problem = self._read_in_place()
                stored = stored or self._read_interrupted_save()
                if stored is not None:
                    return stored, None
                if before == [_version(path) for path in self._paths()]:
                    break
            except OSError:
                errors += 1
                if errors == _MOST_ERRORS:
                    raise
                time.sleep(0.05)
        return None, problem

    def _read_in_place(self) -> tuple[StoredIndex | None, str | None]:
        """The index of the files in place, or None and why they are not used (see read()).

        The metadata file of 0.2.6 and earlier is read first: this version deletes it when it
        saves, so when it is there, it is the one saved last.
        """
        problem = None
        for name in (self.old_metadata_name, self.metadata_name):
            stored, why = self._read_pair(name, self.directory / self.index_name)
            if stored is not None:
                return stored, None
            problem = why or problem
        return None, problem

    def _read_interrupted_save(self) -> StoredIndex | None:
        """The index of a save that is, or was stopped, between its two replacements (see write())."""
        return self._read_pair(self.metadata_name, temporary_file(self.directory / self.index_name))[0]

    def _read_pair(self, metadata_name: str, index_file: Path) -> tuple[StoredIndex | None, str | None]:
        """The index of a metadata file and an index file, or None and why they are not used."""
        old = metadata_name == self.old_metadata_name
        whole = ""
        try:
            metadata = (read_old_metadata if old else read_json)(self.directory / metadata_name)
            whole = f". {metadata_name} is whole: it holds every {self.entry_name} ({len(metadata[self.entries_key])})"
            index = _read_vectors(index_file)
            problem = self._pair_problem(index, metadata)
        except FileNotFoundError:
            if not whole:
                return None, None
            problem = f"{self.index_name} is missing"
        except OSError:
            raise
        except Exception as e:
            problem = f"{self.index_name if whole else metadata_name} cannot be read: {e}"
        if problem is not None:
            return None, problem + whole
        return StoredIndex(index, metadata, old), None

    def _pair_problem(self, index: Any, metadata: dict[str, Any]) -> str | None:  # noqa: ANN401 - a faiss index
        """Why an index file and a metadata file were not saved together, or None when they were.

        The metadata file of a schema index before 0.2.6, and of the examples before 0.2.7,
        has no fingerprint: only the number of its entries is checked.
        """
        entries = metadata[self.entries_key]
        total = index.ntotal
        if len(entries) != total or any(idx not in entries for idx in range(total)):
            return f"{total} vectors for {len(entries)} elements"
        fingerprint = metadata.get("vectors_fingerprint")
        if fingerprint is not None and fingerprint != _vectors_fingerprint(index, self.fingerprint_rows):
            return "the vectors are not the ones the metadata was saved with"
        return None

    def keep_old(self, index: Any, metadata: dict[str, Any]) -> tuple[dict[str, Any], set[str]]:  # noqa: ANN401 - a faiss index
        """Write metadata that 0.2.6 or earlier saved as JSON, in the place of its file (see keep_as_json()).

        With the fingerprint of ``index``, the one it was read with.
        """
        metadata = {**metadata, "vectors_fingerprint": _vectors_fingerprint(index, self.fingerprint_rows)}
        names = (self.old_metadata_name, self.metadata_name, self.index_name)
        with self.save_lock:
            return keep_as_json(metadata, *(self.directory / name for name in names))

    def write(self, index: Any, metadata: dict[str, Any], *, keep_damaged: bool = False) -> None:  # noqa: ANN401 - a faiss index
        """Write the metadata file, with the fingerprint of the index, then the index file.

        Neither file is ever half written (see replace_files()). The metadata file is
        replaced first: until the index file is, the fingerprint tells the old vectors
        apart, and the new ones are read from their temporary file, also after a crash. The
        metadata file of an older version is deleted before the index file is replaced: that
        version, or this one, would take it with the vectors of other elements.

        With ``keep_damaged``, files in place that cannot be used are moved aside first, over
        those of an earlier time.
        """
        fingerprint = _vectors_fingerprint(index, self.fingerprint_rows)
        content = to_json({**metadata, "vectors_fingerprint": fingerprint}, set())
        with self.save_lock:
            # A stopped save has its new vectors only under the temporary name that this one takes
            self.remove_stale_temporary_files()
            replace_files(
                [
                    (self.directory / self.metadata_name, lambda f: f.write(content)),
                    (self.directory / self.old_metadata_name, None),
                    (
                        self.directory / self.index_name,
                        lambda f: faiss.write_index(index, faiss.PyCallbackIOWriter(f.write)),
                    ),
                ],
                before=self._move_damaged_aside if keep_damaged else None,
            )

    def _move_damaged_aside(self) -> None:
        """Move the files in place aside when they cannot be used (see write()).

        Not before the temporary files keep other saves out: the whole files of another save
        would be moved over the damaged ones that it has moved.
        """
        if self._read_in_place()[1] is None:
            return
        for path in self._paths():
            with contextlib.suppress(FileNotFoundError):
                os.replace(path, _moved_aside(path))

    def _paths(self) -> list[Path]:
        return [self.directory / name for name in (self.index_name, self.metadata_name, self.old_metadata_name)]

    def delete(self) -> None:
        """Delete the files of the index, the temporary files of a save and the files moved aside."""
        for path in self._paths():
            for file in (path, temporary_file(path), _moved_aside(path)):
                file.unlink(missing_ok=True)

    def remove_stale_temporary_files(self, *others: str) -> None:
        """Delete the temporary files that a save interrupted by a crash left (see replace_files()).

        A save that was stopped between its two replacements is finished instead. ``others``
        are the names of other files saved in the directory. A temporary file written in the
        last few minutes is left alone: it may be the save of another process sharing the
        directory.
        """
        temporaries = [temporary_file(path) for path in (*self._paths(), *(self.directory / name for name in others))]
        if not any(_is_stale(temporary) for temporary in temporaries):
            return
        index_file = self.directory / self.index_name
        # The first file that a save creates: no other process can begin one while this is there
        lock = temporary_file(self.directory / self.metadata_name)
        try:
            os.close(create_temporary_file(lock))
        except (OSError, SaveInProgressError):
            return  # in a directory that is not writable, or another process is saving
        with contextlib.suppress(OSError):
            if _is_stale(temporary_file(index_file)) and self._read_interrupted_save() is not None:
                (self.directory / self.old_metadata_name).unlink(missing_ok=True)
                os.replace(temporary_file(index_file), index_file)
            for temporary in temporaries:
                delete_stale(temporary)
        lock.unlink(missing_ok=True)
        logger.info("Removed the files left by an interrupted save of an index", path=str(self.directory))
