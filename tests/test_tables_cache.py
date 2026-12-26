"""The disk cache of get_tables() that the database adapters share."""

import pickle
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from nlp2sql.adapters.postgres_repository import PostgreSQLRepository
from nlp2sql.adapters.redshift_adapter import RedshiftRepository
from nlp2sql.ports.schema_repository import TableInfo
from nlp2sql.utils.cache_files import read_json, to_json

POSTGRES_URL = "postgresql://user:pass@localhost/db"
REDSHIFT_URL = "redshift://user:pass@cluster.example.com:5439/db"


def _table(name: str) -> TableInfo:
    return TableInfo(
        name=name,
        schema="public",
        columns=[{"name": "id", "type": "integer", "nullable": False}],
        primary_keys=["id"],
        foreign_keys=[],
        indexes=[],
    )


@pytest.fixture(autouse=True)
def cache_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("NLP2SQL_EMBEDDINGS_DIR", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize(
    ("repository", "url"), [(PostgreSQLRepository, POSTGRES_URL), (RedshiftRepository, REDSHIFT_URL)]
)
def test_tables_saved_by_one_repository_are_loaded_by_the_next(repository: type, url: str) -> None:
    repository(url)._save_tables_to_cache([_table("users")], "public")

    loaded = repository(url)._load_tables_from_cache("public")

    assert [table.name for table in loaded] == ["users"]


@pytest.mark.parametrize(
    ("repository", "url"), [(PostgreSQLRepository, POSTGRES_URL), (RedshiftRepository, REDSHIFT_URL)]
)
def test_an_empty_schema_is_not_remembered(repository: type, url: str) -> None:
    # nlp2sql refuses to ask about a schema with no tables (#131): a remembered empty list
    # would keep refusing for the whole TTL after the tables are created
    instance = repository(url)

    instance._save_tables_to_cache([], "public")

    assert not instance._get_tables_cache_path("public").exists()
    assert instance._load_tables_from_cache("public") is None


def test_an_empty_list_saved_by_an_older_release_is_not_used() -> None:
    # 0.2.3 saved the empty list of a PostgreSQL schema, and of a schema that did not exist
    repository = PostgreSQLRepository(POSTGRES_URL)
    repository._save_tables_to_cache([_table("users")], "nope")
    path = repository._get_tables_cache_path("nope")
    path.write_bytes(to_json({**read_json(path), "tables": [], "table_count": 0}))

    assert repository._load_tables_from_cache("nope") is None


def test_a_file_written_for_another_cache_version_is_ignored() -> None:
    repository = PostgreSQLRepository(POSTGRES_URL)
    repository._save_tables_to_cache([_table("users")], "public")
    path = repository._get_tables_cache_path("public")
    path.write_bytes(to_json({**read_json(path), "version": "0"}))

    assert repository._load_tables_from_cache("public") is None


@pytest.mark.parametrize("damage", ["not JSON", "cut", "a list", "another field"])
def test_a_file_that_is_not_a_cache_is_ignored(damage: str) -> None:
    repository = PostgreSQLRepository(POSTGRES_URL)
    repository._save_tables_to_cache([_table("users")], "public")
    path = repository._get_tables_cache_path("public")
    content = read_json(path)
    path.write_bytes(
        {
            "not JSON": b"\x80\x04}.",
            "cut": path.read_bytes()[:-20],
            "a list": b"[1]",
            "another field": to_json({**content, "tables": [{**content["tables"][0], "owner": "x"}]}),
        }[damage]
    )

    assert repository._load_tables_from_cache("public") is None


def test_the_tables_read_back_are_equal() -> None:
    # What the drivers may give in a catalog: numbers, dates and text of any kind
    table = _table("users")
    table.columns[0].update(default=Decimal("1.50"), max_length=None, since=datetime(2026, 1, 2, 3, 4, 5, 6))
    table.foreign_keys.append({"column": "store_id", "ref_table": "stores", "ref_schema": "crm", "ref_column": "id"})
    table.indexes.append({"name": "users_pk", "columns": ["id"], "unique": True, "partial": ("a", b"\x00")})
    table.row_count, table.description, table.last_updated = 2**40, 'Caf\u00e9 "users"\n', datetime.now()
    PostgreSQLRepository(POSTGRES_URL)._save_tables_to_cache([table, _table("stores")], "public")

    assert PostgreSQLRepository(POSTGRES_URL)._load_tables_from_cache("public") == [table, _table("stores")]


def test_a_list_that_would_not_be_read_back_equal_is_not_saved() -> None:
    # An adapter of your own, built on one of these, may give the objects of its driver
    repository = PostgreSQLRepository(POSTGRES_URL)
    table = _table("users")
    table.columns[0]["type"] = Path("integer")

    repository._save_tables_to_cache([table], "public")

    assert not repository._get_tables_cache_path("public").exists()


# ── The pickle file of 0.2.6 and earlier ──────────────────────────────────


def _write_as_0_2_6(repository: PostgreSQLRepository, tables: list[TableInfo]) -> Path:
    path = repository._get_tables_cache_path("public").with_suffix(".pkl")
    data = {"created_at": datetime.now(), "schema_name": "public", "table_count": len(tables)}
    path.write_bytes(pickle.dumps({**data, "tables": tables, "version": repository.tables_cache_version}))
    return path


def test_the_file_of_an_older_version_is_not_read_and_the_next_save_deletes_it() -> None:
    # Left there, 0.2.6 would use it again after a downgrade, whatever its tables are by then
    repository = PostgreSQLRepository(POSTGRES_URL)
    old = _write_as_0_2_6(repository, [_table("users")])

    assert repository._load_tables_from_cache("public") is None

    repository._save_tables_to_cache([_table("orders")], "public")
    assert not old.exists()
    assert [table.name for table in repository._load_tables_from_cache("public")] == ["orders"]


def test_a_list_saved_before_the_one_of_an_older_version_is_not_used() -> None:
    # After a downgrade 0.2.6 read the tables again, and recorded the refresh for both
    repository = PostgreSQLRepository(POSTGRES_URL)
    repository._save_tables_to_cache([_table("users")], "public")
    _write_as_0_2_6(repository, [_table("users"), _table("orders")])

    assert repository._load_tables_from_cache("public") is None


@pytest.mark.asyncio
async def test_refresh_schema_deletes_the_file_of_an_older_version() -> None:
    repository = PostgreSQLRepository(POSTGRES_URL)
    old = _write_as_0_2_6(repository, [_table("users")])

    await repository.refresh_schema()

    assert not old.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repository", "url"), [(PostgreSQLRepository, POSTGRES_URL), (RedshiftRepository, REDSHIFT_URL)]
)
async def test_refresh_schema_drops_only_the_file_of_its_schema(repository: type, url: str) -> None:
    repo = repository(url)
    repo._save_tables_to_cache([_table("users")], "public")
    repo._save_tables_to_cache([_table("events")], "analytics")

    await repo.refresh_schema()
    await repo.refresh_schema()  # nothing left to drop: no error

    assert repo._load_tables_from_cache("public") is None
    assert [table.name for table in repo._load_tables_from_cache("analytics")] == ["events"]
