"""Writable directory resolution for persistent data (FAISS indexes, metadata).

Provides a three-level fallback strategy so that embedding indexes can be
persisted in both development and containerized environments (e.g., Claude
Desktop MCP where the working directory may be read-only).

Used by SchemaEmbeddingManager, ExampleStore, the schema repositories' table caches
and the ``nlp2sql cache`` commands, which must look where the library writes.
replace_files() writes the schema index and the record of the last refresh of the
tables without leaving a file half written.
"""

import hashlib
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO

from ..schema.filters import schema_filters_key
from .logger import get_logger

logger = get_logger(__name__)

# (environment variable, ./default subdirectory, /tmp fallback) for get_data_directory
EMBEDDINGS_LOCATION = ("NLP2SQL_EMBEDDINGS_DIR", "embeddings", "nlp2sql_embeddings")
EXAMPLES_LOCATION = ("NLP2SQL_EXAMPLES_DIR", "examples_index", "nlp2sql_examples")


def index_directory_name(database_url: str, schema_name: str, schema_filters: Mapping[str, Any] | None = None) -> str:
    """Directory of one database and schema's schema index and example index.

    The schema index holds only the tables its filters keep, so one built with other
    filters must not be reused: with ``schema_filters`` other than the defaults,
    the name is that of the index without filters, a dash and a digest of the filters
    (``schema_filters_key()``: the order of keys and names does not count, but filters
    are compared by what they say, not by the tables they keep). Without filters, or with
    only the defaults, it is the name 0.2.4 used, so that index is still found. The
    example index does not depend on the filters and is named without them.
    """
    name = hashlib.md5(f"{database_url}:{schema_name}".encode(), usedforsecurity=False).hexdigest()
    filters_key = schema_filters_key(schema_filters)
    if not filters_key:
        return name
    return f"{name}-{hashlib.md5(filters_key.encode(), usedforsecurity=False).hexdigest()[:12]}"


def tables_cache_directory_name(database_url: str) -> str:
    """Directory of one database's table caches (``tables_cache_<schema>.pkl``)."""
    return hashlib.md5(database_url.encode(), usedforsecurity=False).hexdigest()[:12]


def temporary_file(path: Path) -> Path:
    """The name ``path`` is written under before replace_files() moves it into place."""
    return path.with_name(f"{path.name}.tmp")


def replace_files(files: Sequence[tuple[Path, Callable[[BinaryIO], object]]]) -> None:
    """Write each file to its temporary name, then move them all into place, in order.

    Each function writes its file's content to the file object it is given, which is then
    flushed and synced to disk. Only once every file is written does each replace its
    path (os.replace), so a reader never finds a file half written. When a write fails,
    the temporary files are deleted and the files in place are left as they were. A
    crash between two replacements leaves the first files new and the others old: a
    reader that needs them to match checks them. The temporary names are fixed
    (temporary_file()), so a file left by a crash is overwritten by the next write.
    """
    written: list[Path] = []
    try:
        for path, write in files:
            temporary = temporary_file(path)
            written.append(temporary)
            with open(temporary, "wb") as f:
                write(f)
                f.flush()
                os.fsync(f.fileno())
        for temporary, (path, _) in zip(written, files, strict=True):
            os.replace(temporary, path)
    except BaseException:
        for temporary in written:
            temporary.unlink(missing_ok=True)
        raise


def _tmp_fallback_directory(tmp_fallback: str) -> Path:
    return Path(f"/tmp/{tmp_fallback}")  # noqa: S108 — fallback when the working directory is read-only


def get_data_directory(
    env_var: str,
    default_subdir: str,
    tmp_fallback: str,
) -> Path:
    """Resolve a writable directory with a three-level fallback chain.

    Resolution order:
        1. Value of *env_var* environment variable (explicit user config).
        2. ``./{default_subdir}`` under the current working directory
           (development default), verified writable via a probe file.
        3. ``/tmp/{tmp_fallback}`` (containerized / sandboxed fallback).

    Args:
        env_var: Environment variable name to check first.
        default_subdir: Subdirectory name under CWD for the development default.
        tmp_fallback: Directory name under ``/tmp`` for the container fallback.

    Returns:
        Path to a writable directory (created if necessary).
    """
    # 1. Explicit config via environment variable
    explicit_dir = os.getenv(env_var)
    if explicit_dir:
        return Path(explicit_dir)

    # 2. Development default with writable probe
    local_dir = Path(f"./{default_subdir}")
    try:
        local_dir.mkdir(parents=True, exist_ok=True)
        test_file = local_dir / ".write_test"
        test_file.touch()
        test_file.unlink()
        return local_dir
    except (OSError, PermissionError):
        pass

    # 3. Containerized fallback
    tmp_dir = _tmp_fallback_directory(tmp_fallback)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    logger.info(
        "Using /tmp fallback for data directory (current directory not writable)",
        path=str(tmp_dir),
        env_var=env_var,
    )
    return tmp_dir


def existing_data_directories(env_var: str, default_subdir: str, tmp_fallback: str) -> list[Path]:
    """Where get_data_directory() may have written, without creating anything.

    With *env_var* set, only that directory; otherwise ``./{default_subdir}`` and the
    ``/tmp/{tmp_fallback}`` fallback. Only directories that exist are returned.
    """
    explicit_dir = os.getenv(env_var)
    candidates = (
        [Path(explicit_dir)] if explicit_dir else [Path(f"./{default_subdir}"), _tmp_fallback_directory(tmp_fallback)]
    )
    return [path for path in candidates if path.is_dir()]
