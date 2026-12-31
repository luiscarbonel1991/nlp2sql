"""Where the caches go when the working directory is read-only: /tmp only when it is the user's own."""

import os
import stat
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_schema_index_sync import CountingEmbeddings

from nlp2sql.schema.embedding_manager import SchemaEmbeddingManager
from nlp2sql.schema.example_store import ExampleStore
from nlp2sql.utils import storage
from nlp2sql.utils.storage import EMBEDDINGS_LOCATION, existing_data_directories, get_data_directory

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs a directory the tests cannot write, and an owner"
)


@pytest.fixture
def shared(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """The /tmp fallback, in a folder of the test, seen from a working directory that is read-only."""
    monkeypatch.delenv("NLP2SQL_EMBEDDINGS_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(storage, "_tmp_fallback_directory", lambda name: tmp_path / "tmp" / name)
    working = tmp_path / "read-only"
    working.mkdir(mode=0o555)
    monkeypatch.chdir(working)
    yield tmp_path / "tmp" / "nlp2sql_embeddings"
    working.chmod(0o755)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "home" / ".cache" / "nlp2sql" / "embeddings"


@pytest.fixture
def warnings_logged(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level("WARNING", logger="nlp2sql")
    return caplog


def test_the_tmp_directory_is_created_for_this_user_alone(shared: Path, home: Path) -> None:
    umask = os.umask(0o002)
    try:
        assert get_data_directory(*EMBEDDINGS_LOCATION) == shared
    finally:
        os.umask(umask)

    assert stat.filemode(shared.stat().st_mode) == "drwx------"
    assert get_data_directory(*EMBEDDINGS_LOCATION) == shared
    assert existing_data_directories(*EMBEDDINGS_LOCATION) == [shared]
    assert not home.exists()


def test_the_one_that_0_2_6_created_is_still_used(shared: Path) -> None:
    shared.mkdir(parents=True, mode=0o755)

    assert get_data_directory(*EMBEDDINGS_LOCATION) == shared


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o1777], ids=oct)
def test_one_that_others_can_write_to_is_not_used(
    shared: Path, home: Path, warnings_logged: pytest.LogCaptureFixture, mode: int
) -> None:
    shared.mkdir(parents=True)
    shared.chmod(mode)

    assert get_data_directory(*EMBEDDINGS_LOCATION) == home
    assert stat.filemode(home.stat().st_mode) == "drwx------"
    assert get_data_directory(*EMBEDDINGS_LOCATION) == home
    # Once, when the directory in the home is created
    assert len([record for record in warnings_logged.records if "is not used" in record.getMessage()]) == 1
    # What 0.2.6 left there is still this user's to list and to clear
    assert existing_data_directories(*EMBEDDINGS_LOCATION) == [shared, home]


def test_one_of_another_user_is_neither_used_nor_listed(
    shared: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared.mkdir(parents=True, mode=0o755)
    monkeypatch.setattr(os, "getuid", lambda: shared.stat().st_uid + 1)

    assert get_data_directory(*EMBEDDINGS_LOCATION) == home
    assert existing_data_directories(*EMBEDDINGS_LOCATION) == [home]


@pytest.mark.parametrize("kind", ["link", "file"])
def test_a_name_taken_by_something_else_is_not_used(shared: Path, home: Path, tmp_path: Path, kind: str) -> None:
    shared.parent.mkdir()
    if kind == "link":
        (tmp_path / "elsewhere").mkdir()
        shared.symlink_to(tmp_path / "elsewhere")
    else:
        shared.write_text("")

    assert get_data_directory(*EMBEDDINGS_LOCATION) == home
    assert existing_data_directories(*EMBEDDINGS_LOCATION) == [home]


def test_the_error_when_neither_can_be_used_names_the_directory_and_the_variable(
    shared: Path, home: Path, tmp_path: Path, warnings_logged: pytest.LogCaptureFixture
) -> None:
    # A container whose root is read-only, with a volume at the /tmp name that is open to all
    shared.mkdir(parents=True)
    shared.chmod(0o1777)
    (tmp_path / "home").mkdir(mode=0o555)

    with pytest.raises(PermissionError) as error:
        get_data_directory(*EMBEDDINGS_LOCATION)

    message = str(error.value)
    assert "set NLP2SQL_EMBEDDINGS_DIR to a directory" in message
    assert str(shared) in message
    assert str(home) in message
    assert warnings_logged.records == []


def test_an_index_path_needs_no_other_directory(shared: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # None of the others can be used here (see the test above)
    monkeypatch.delenv("NLP2SQL_EXAMPLES_DIR", raising=False)
    for directory in (shared, shared.with_name("nlp2sql_examples")):
        directory.mkdir(parents=True)
        directory.chmod(0o1777)
    (tmp_path / "home").mkdir(mode=0o555)
    chosen = tmp_path / "chosen"

    assert ExampleStore(CountingEmbeddings(), index_path=chosen).index_path == chosen
    manager = SchemaEmbeddingManager("postgresql://db/cafe", CountingEmbeddings(), index_path=chosen)
    assert manager.index_path.parent == chosen


def test_the_variable_decides_alone(shared: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chosen = tmp_path / "chosen"
    chosen.mkdir(mode=0o777)
    monkeypatch.setenv("NLP2SQL_EMBEDDINGS_DIR", str(chosen))

    assert get_data_directory(*EMBEDDINGS_LOCATION) == chosen
    assert existing_data_directories(*EMBEDDINGS_LOCATION) == [chosen]
    assert not shared.exists()
