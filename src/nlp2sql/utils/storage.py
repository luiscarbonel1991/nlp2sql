"""Writable directory resolution for persistent data (FAISS indexes, metadata).

Provides a fallback strategy so that embedding indexes can be
persisted in both development and containerized environments (e.g., Claude
Desktop MCP where the working directory may be read-only).

Used by SchemaEmbeddingManager, ExampleStore, the schema repositories' table caches
and the ``nlp2sql cache`` commands, which must look where the library writes.
replace_files() writes the schema index and the record of the last refresh of the
tables without leaving a file half written.
"""

import contextlib
import hashlib
import os
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO

from ..schema.filters import schema_filters_key
from .logger import get_logger

try:
    import fcntl
except ImportError:  # on Windows
    fcntl = None  # type: ignore[assignment]

logger = get_logger(__name__)

# (environment variable, ./default subdirectory, /tmp fallback) for get_data_directory()
EMBEDDINGS_LOCATION = ("NLP2SQL_EMBEDDINGS_DIR", "embeddings", "nlp2sql_embeddings")
EXAMPLES_LOCATION = ("NLP2SQL_EXAMPLES_DIR", "examples_index", "nlp2sql_examples")
# A temporary file of replace_files() older than this was left by a crash; a younger one
# may be another process's save in progress
STALE_TEMPORARY_SECONDS = 600


class SaveInProgressError(Exception):
    """replace_files() found a temporary file of another save of the same files, a recent one."""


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
    """Directory of one database's table caches (``tables_cache_<schema>.json``)."""
    return hashlib.md5(database_url.encode(), usedforsecurity=False).hexdigest()[:12]


def temporary_file(path: Path) -> Path:
    """The name ``path`` is written under before replace_files() moves it into place."""
    return path.with_name(f"{path.name}.tmp")


def replace_files(
    files: Sequence[tuple[Path, Callable[[BinaryIO], object] | None]], before: Callable[[], None] | None = None
) -> None:
    """Write each file to its temporary name, then move them all into place, in order.

    Each function writes its file's content to the file object it is given, which is then
    flushed and synced to disk. Only once every file is written does each replace its
    path (os.replace), so a reader never finds a file half written. A path with None for
    its function, a file that the others take the place of, is deleted at its place in the
    order. A crash between two replacements leaves the first files new and the others old:
    a reader that needs them to match checks them, and finds the others under their
    temporary names. ``before`` is called just before the first replacement, when no other
    save of the same files is under way.

    The temporary names are fixed (temporary_file()), and each is created only when it is
    not there: of two processes saving the same files at once, the first to create one
    writes them all, and the other gets a SaveInProgressError, having written and removed
    nothing. One older than STALE_TEMPORARY_SECONDS was left by a crash, and is replaced.
    When a write fails, the temporary files this save created are deleted, and the files
    in place are left as they were.
    """
    written: list[Path] = []
    try:
        for path, write in files:
            if write is None:
                continue
            temporary = temporary_file(path)
            descriptor = create_temporary_file(temporary)
            written.append(temporary)
            with os.fdopen(descriptor, "wb") as f:
                write(f)
                f.flush()
                os.fsync(f.fileno())
        if before is not None:
            before()
        for path, write in files:
            if write is None:
                path.unlink(missing_ok=True)
            else:
                os.replace(temporary_file(path), path)
                written.clear()  # the others are needed from here on, also when their replacement fails
    except BaseException:
        for temporary in written:
            temporary.unlink(missing_ok=True)
        raise


def create_temporary_file(temporary: Path) -> int:
    """Create ``temporary`` and open it for writing, unless another save has created it."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    for _ in range(2):
        try:
            return os.open(temporary, flags, 0o666)
        except FileExistsError:
            if not delete_stale(temporary):
                break
    raise SaveInProgressError(f"another save is writing {temporary}")


def delete_stale(temporary: Path) -> bool:
    """Delete a temporary file older than STALE_TEMPORARY_SECONDS. Whether there is none any more.

    Several processes may find the one that a crash left, and a save creates its own once
    one of them has deleted it. So each locks the file it has found before it looks at the
    one that is there (not on Windows, where an open file cannot be deleted).
    """
    try:
        with contextlib.nullcontext() if fcntl is None else temporary.open("rb") as found:
            if found is not None:
                with contextlib.suppress(OSError):  # a file system without locks
                    fcntl.flock(found, fcntl.LOCK_EX)
            if time.time() - temporary.stat().st_mtime <= STALE_TEMPORARY_SECONDS:
                return False
            temporary.unlink()
    except FileNotFoundError:
        pass  # deleted by another process, or moved into place by its save
    return True


def _tmp_fallback_directory(tmp_fallback: str) -> Path:
    return Path(f"/tmp/{tmp_fallback}")  # noqa: S108 — used only when it is this user's own (see _belongs_to_user())


def _home_fallback_directory(default_subdir: str) -> Path:
    return Path(os.path.expanduser("~/.cache/nlp2sql")) / default_subdir


def _belongs_to_user(path: Path, *, alone: bool) -> bool:
    """Whether ``path`` is a directory, not a link, of the current user.

    With ``alone``, no other user may write to it either. Windows gives a directory no such
    owner and mode: there, any directory counts.
    """
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    if not hasattr(os, "getuid"):
        return True
    writable_by_others = info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    return info.st_uid == os.getuid() and not (alone and writable_by_others)


def get_data_directory(
    env_var: str,
    default_subdir: str,
    tmp_fallback: str,
) -> Path:
    """Resolve a writable directory with a fallback chain.

    Resolution order:
        1. Value of *env_var* environment variable (explicit user config).
        2. ``./{default_subdir}`` under the current working directory
           (development default), verified writable via a probe file.
        3. ``/tmp/{tmp_fallback}`` (containerized / sandboxed fallback), created for the
           current user alone. One that is there already is used only when it belongs to
           the current user and no other user can write to it.
        4. ``~/.cache/nlp2sql/{default_subdir}``. When it cannot be created, an OSError
           names the variable to set.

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
    with contextlib.suppress(OSError):  # a file or a broken link has its name
        tmp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if _belongs_to_user(tmp_dir, alone=True):
        logger.info(
            "Using /tmp fallback for data directory (current directory not writable)",
            path=str(tmp_dir),
            env_var=env_var,
        )
        return tmp_dir

    # 4. The /tmp directory is another user's, or others can write to it
    home_dir = _home_fallback_directory(default_subdir)
    if not home_dir.is_dir():
        try:
            home_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as e:
            raise OSError(
                e.errno,
                f"{e.strerror}: no directory to keep the caches in. The working directory is read-only, {tmp_dir} "
                f"is not a directory of this user alone, and {home_dir} cannot be created: "
                f"set {env_var} to a directory that this process can write to",
            ) from e
        logger.warning(
            "The /tmp fallback for the data directory is not used, because it does not belong to this user alone: "
            "a directory in the user's home is used instead",
            not_used=str(tmp_dir),
            path=str(home_dir),
            env_var=env_var,
        )
    return home_dir


def existing_data_directories(env_var: str, default_subdir: str, tmp_fallback: str) -> list[Path]:
    """Where get_data_directory() may have written, without creating anything.

    With *env_var* set, only that directory; otherwise ``./{default_subdir}``, the
    ``/tmp/{tmp_fallback}`` fallback when it is the current user's (0.2.6 also wrote to one
    that others can write to), and the fallback in the user's home. Only directories that
    exist are returned.
    """
    explicit_dir = os.getenv(env_var)
    if explicit_dir:
        candidates = [Path(explicit_dir)]
    else:
        tmp_dir = _tmp_fallback_directory(tmp_fallback)
        candidates = [
            Path(f"./{default_subdir}"),
            *([tmp_dir] if _belongs_to_user(tmp_dir, alone=False) else []),
            _home_fallback_directory(default_subdir),
        ]
    return [path for path in candidates if path.is_dir()]
