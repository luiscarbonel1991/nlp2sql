"""`nlp2sql cache` finds the caches where the library writes them, and deletes only those.

Before, `cache info` looked for ./schema_index.faiss and ./query_cache.db, so it missed
the per-database indexes, and `cache clear --embeddings` deleted the whole embeddings
directory (table caches included) while leaving the example index.
tests/test_cli_against_postgres.py and tests/test_cli_against_mysql_servers.py check the same
commands on caches written by connect().
"""

import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest
from click.testing import CliRunner

from nlp2sql.cli import cli
from nlp2sql.utils.cache_files import to_json
from nlp2sql.utils.storage import index_directory_name, tables_cache_directory_name

URL = "postgresql://analyst:s3cret@db.example.com:5432/warehouse"
OTHER_URL = "postgresql://analyst:s3cret@db.example.com:5432/staging"


def _write(path: Path, content: bytes = b"x" * 2048) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _tables_cache(path: Path, table_count: int) -> Path:
    data = {"tables": [], "created_at": datetime.now(), "schema_name": "public", "table_count": table_count}
    return _write(path, to_json(data))


@pytest.fixture
def caches(isolated_caches: Path) -> dict[str, Path]:
    embeddings, examples = isolated_caches / "embeddings", isolated_caches / "examples"
    index = embeddings / index_directory_name(URL, "public")
    other_index = embeddings / index_directory_name(OTHER_URL, "public")
    example_index = examples / index_directory_name(URL, "public")
    return {
        "schema_index": _write(index / "schema_index.faiss"),
        "schema_metadata": _write(index / "schema_metadata.json"),
        "other_schema_index": _write(other_index / "schema_index.faiss"),
        "tables": _tables_cache(embeddings / tables_cache_directory_name(URL) / "tables_cache_public.json", 9),
        "other_tables": _tables_cache(
            embeddings / tables_cache_directory_name(OTHER_URL) / "tables_cache_public.json", 4
        ),
        "example_index": _write(example_index / "examples_index.faiss"),
        "example_metadata": _write(example_index / "examples_metadata.json"),
        "unrelated": _write(embeddings / "notes" / "README.txt"),
    }


def _run(*args: str):
    return CliRunner().invoke(cli, ["cache", *args])


def test_info_lists_every_cache_with_its_location(caches):
    result = _run("info")

    assert result.exit_code == 0, result.output
    assert "Schema indexes: 2" in result.stdout
    assert str(caches["schema_index"].parent.resolve()) in result.stdout
    assert "Table caches: 2" in result.stdout
    assert "9 tables (schema: public" in result.stdout
    assert "Example indexes: 1" in result.stdout
    assert str(caches["example_index"].parent.resolve()) in result.stdout
    assert "query_cache.db" not in result.stdout


def test_info_for_one_database(caches):
    result = _run("info", "--database-url", OTHER_URL)

    assert result.exit_code == 0, result.output
    assert "analyst:***@" in result.stdout
    assert "s3cret" not in result.output
    assert str(caches["other_schema_index"].parent.resolve()) in result.stdout
    assert str(caches["schema_index"].parent.resolve()) not in result.stdout
    assert "4 tables" in result.stdout
    assert "Example indexes: none found" in result.stdout


def test_clear_embeddings_removes_indexes_and_keeps_table_caches(caches):
    result = _run("clear", "--embeddings")

    assert result.exit_code == 0, result.output
    for name in ("schema_index", "schema_metadata", "other_schema_index", "example_index", "example_metadata"):
        assert not caches[name].exists(), name
    assert not caches["schema_index"].parent.exists()
    assert caches["tables"].exists() and caches["other_tables"].exists()
    assert caches["unrelated"].exists()
    assert "Cleared 5 cache file(s)" in result.stdout


def test_clear_tables_for_one_database(caches):
    result = _run("clear", "--tables", "--database-url", URL)

    assert result.exit_code == 0, result.output
    assert not caches["tables"].exists()
    assert caches["other_tables"].exists()
    assert caches["schema_index"].exists()


def test_clear_all_never_touches_other_files(caches, isolated_caches):
    result = _run("clear", "--all")

    assert result.exit_code == 0, result.output
    remaining = sorted(p.relative_to(isolated_caches) for p in isolated_caches.rglob("*") if p.is_file())
    assert remaining == [Path("embeddings/notes/README.txt")]
    assert (isolated_caches / "embeddings").is_dir() and (isolated_caches / "examples").is_dir()


def _old_caches(isolated_caches: Path) -> list[Path]:
    """The files that 0.2.6 and earlier wrote for URL, and one that a crash in a save left."""
    index = isolated_caches / "embeddings" / index_directory_name(URL, "public")
    examples = isolated_caches / "examples" / index_directory_name(URL, "public")
    tables = isolated_caches / "embeddings" / tables_cache_directory_name(URL)
    names = [index / "schema_metadata.pkl", index / "schema_metadata.pkl.tmp", examples / "examples_metadata.pkl"]
    return [_write(path) for path in [*names, tables / "tables_cache_public.pkl"]]


@pytest.mark.parametrize("arguments", [[], ["--database-url", URL]], ids=["all", "one database"])
def test_the_files_of_older_versions_are_listed_and_deleted(isolated_caches: Path, arguments: list[str]) -> None:
    old = _old_caches(isolated_caches)

    info = _run("info", *arguments)
    clear = _run("clear", "--all", *arguments)

    assert info.exit_code == 0, info.output
    assert all(path.name in info.stdout for path in old)
    assert "tables_cache_public.pkl: written by nlp2sql 0.2.6 or earlier, no longer read (2.0 KB)" in info.stdout
    assert clear.exit_code == 0, clear.output
    assert "Cleared 4 cache file(s)" in clear.stdout
    assert not [path for path in isolated_caches.rglob("*") if path.is_file()]


def test_info_goes_on_after_a_table_cache_it_cannot_read(caches: dict[str, Path]) -> None:
    caches["tables"].write_bytes(b"[]")

    result = _run("info")

    assert result.exit_code == 0, result.output
    assert "[ERROR]" in result.stdout
    assert "4 tables (schema: public" in result.stdout


def test_clear_needs_to_be_told_what(caches):
    assert _run("clear").exit_code == 1


def test_there_is_no_query_cache_to_clear(caches):
    result = _run("clear", "--queries")

    assert result.exit_code == 0, result.output
    assert "no query cache on disk" in result.stdout
    assert caches["schema_index"].exists()


# On MySQL and MariaDB the default schema, "public", means the database of the URL: the
# repository names the table list on disk after that database, and the indexes keep the name
# the caller gave. `cache` looked for both under --schema: with the default it missed the
# table list, and with the database's name the indexes built without a schema.
MYSQL_URLS = [
    "mysql://analyst:s3cret@db.example.com:3306/shop",
    "mysql+pymysql://analyst:s3cret@db.example.com/shop",
    "mariadb://analyst:s3cret@db.example.com:3307/shop?charset=utf8mb4",
    "MySQL://analyst:s3cret@db.example.com:3306/shop",
]


@dataclass
class MySQLCaches:
    """What connect() leaves on disk for the database of the URL, and for another one of the server."""

    of_the_url: list[Path]
    of_another_database: list[Path]


def _mysql_caches(folder: Path, url: str, tables_file: str = "tables_cache_shop.json") -> MySQLCaches:
    embeddings, examples = folder / "embeddings", folder / "examples"
    tables = embeddings / tables_cache_directory_name(url)
    filters = {"include_tables": ["orders"]}
    return MySQLCaches(
        of_the_url=[
            _tables_cache(tables / tables_file, 9),
            # connect(url), the same with schema filters, and with schema="shop" and schema=""
            _write(embeddings / index_directory_name(url, "public") / "schema_index.faiss"),
            _write(embeddings / index_directory_name(url, "public", filters) / "schema_index.faiss"),
            _write(embeddings / index_directory_name(url, "shop") / "schema_index.faiss"),
            _write(embeddings / index_directory_name(url, "") / "schema_index.faiss"),
            _write(examples / index_directory_name(url, "public") / "examples_index.faiss"),
        ],
        of_another_database=[
            _tables_cache(tables / "tables_cache_sales.json", 4),
            _write(embeddings / index_directory_name(url, "sales") / "schema_index.faiss"),
        ],
    )


@pytest.mark.parametrize("schema", [[], ["--schema", "public"], ["--schema", ""], ["--schema", "shop"]])
@pytest.mark.parametrize("url", MYSQL_URLS)
def test_mysql_database_is_found_by_the_default_schema_and_by_its_name(
    isolated_caches: Path, url: str, schema: list[str]
) -> None:
    caches = _mysql_caches(isolated_caches, url)

    info = _run("info", "--database-url", url, *schema)
    clear = _run("clear", "--all", "--database-url", url, *schema)

    assert info.exit_code == 0, info.output
    assert "Schema indexes: 4" in info.stdout
    assert "Table caches: 1" in info.stdout
    assert "9 tables" in info.stdout
    assert "Example indexes: 1" in info.stdout
    assert clear.exit_code == 0, clear.output
    assert "Cleared 6 cache file(s)" in clear.stdout
    assert not [path for path in caches.of_the_url if path.exists()]
    assert all(path.exists() for path in caches.of_another_database)


@pytest.mark.parametrize("url", MYSQL_URLS)
def test_mysql_clear_tables_deletes_the_table_list_alone(isolated_caches: Path, url: str) -> None:
    caches = _mysql_caches(isolated_caches, url)

    result = _run("clear", "--tables", "--database-url", url)

    assert result.exit_code == 0, result.output
    assert "Cleared 1 cache file(s)" in result.stdout
    tables, *indexes = caches.of_the_url
    assert not tables.exists()
    assert all(path.exists() for path in [*indexes, *caches.of_another_database])


@pytest.mark.parametrize("url", MYSQL_URLS)
def test_another_mysql_database_does_not_take_the_caches_of_the_url(isolated_caches: Path, url: str) -> None:
    caches = _mysql_caches(isolated_caches, url)

    result = _run("clear", "--all", "--database-url", url, "--schema", "sales")

    assert result.exit_code == 0, result.output
    assert "Cleared 2 cache file(s)" in result.stdout
    assert all(path.exists() for path in caches.of_the_url)
    assert not [path for path in caches.of_another_database if path.exists()]


def test_mysql_database_name_is_read_decoded_from_the_url(isolated_caches: Path) -> None:
    url = "mysql://analyst:s3cret@db.example.com/caf%C3%A9%20shop"
    _mysql_caches(isolated_caches, url, tables_file="tables_cache_café shop.json")

    result = _run("clear", "--tables", "--database-url", url)

    assert "Cleared 1 cache file(s)" in result.stdout, result.output


@pytest.mark.parametrize(
    "url",
    [
        "mysql://analyst:s3cret@db.example.com:3306",
        "mysql://analyst:s3cret@db.example.com:3306/",
        "mysql://analyst:s3cret@db.example.com:port/shop",
        "mysql://analyst:s3cret@[db.example.com/shop",
        "mysql://analyst:s3cret@db.example.com/shop?local_infile=1",
    ],
)
def test_mysql_url_that_cannot_connect_has_no_caches_and_is_no_error(isolated_caches: Path, url: str) -> None:
    for command in (["info"], ["clear", "--all"]):
        result = _run(*command, "--database-url", url)

        assert result.exit_code == 0, result.output
        assert "none found" in result.stdout or "No cache files found to clear" in result.stdout
        assert "s3cret" not in result.output


def test_mysql_caches_are_found_without_the_driver(isolated_caches: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # `pip install nlp2sql` has no PyMySQL, and the caches may be another environment's
    monkeypatch.setitem(sys.modules, "pymysql", None)
    url = MYSQL_URLS[0]
    _mysql_caches(isolated_caches, url)

    result = _run("clear", "--all", "--database-url", url)

    assert "Cleared 6 cache file(s)" in result.stdout, result.output


def test_postgresql_schema_named_like_the_database_is_another_schema(isolated_caches: Path) -> None:
    embeddings = isolated_caches / "embeddings"
    named = _tables_cache(embeddings / tables_cache_directory_name(URL) / "tables_cache_warehouse.json", 3)
    index = _write(embeddings / index_directory_name(URL, "warehouse") / "schema_index.faiss")

    default = _run("clear", "--all", "--database-url", URL)

    assert "No cache files found to clear" in default.stdout, default.output
    assert named.exists() and index.exists()
