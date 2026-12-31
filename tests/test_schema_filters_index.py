"""Tables outside the schema filters never reach the prompt, whatever the schema index holds (#162).

The schema index was keyed by the database URL and the schema only. An index built
without filters was reused by a run with ``include_tables``: its embedding hits were not
checked against the filtered table list, so a table the user had excluded was loaded with
get_table_info() and put in the prompt. Now the hits of tables outside the filters are
dropped, without taking the places of the tables the filters keep, and filters that change
which tables are kept have an index of their own. Without filters the index keeps the
name 0.2.4 gave it, so nobody pays a rebuild.
"""

import hashlib
import re
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from click.testing import CliRunner

from nlp2sql.adapters.openai_adapter import OpenAIAdapter
from nlp2sql.cli import cli, find_cache_files
from nlp2sql.core.entities import DatabaseType
from nlp2sql.ports.ai_provider import AIProviderPort, AIProviderType, QueryContext, QueryResponse
from nlp2sql.ports.embedding_provider import EmbeddingProviderPort
from nlp2sql.ports.schema_repository import SchemaMetadata, SchemaRepositoryPort, TableInfo
from nlp2sql.schema.embedding_manager import SchemaEmbeddingManager
from nlp2sql.schema.example_store import ExampleStore
from nlp2sql.schema.filters import schema_filters_key
from nlp2sql.schema.manager import SchemaManager, tables_refresh_due
from nlp2sql.services.query_service import QueryGenerationService
from nlp2sql.utils.cache_files import read_json
from nlp2sql.utils.storage import index_directory_name

URL = "postgresql://analyst:s3cret@db.example.com:5432/shop"
KEPT = ["orders", "order_items"]
FILTERS = {"include_tables": KEPT}
# Elements of the two kept tables in the schema index: each table and its four columns
KEPT_ELEMENTS = 2 + 4 + 4
TOP_K = 5
QUESTION = "Which customer name has the most orders?"


def _legacy_name(url: str = URL, schema: str = "public") -> str:
    """The directory name 0.2.4 gave the index of a database and schema."""
    return hashlib.md5(f"{url}:{schema}".encode(), usedforsecurity=False).hexdigest()


# ── Doubles ───────────────────────────────────────────────────────────────


class WordEmbeddings(EmbeddingProviderPort):
    """Counts of a few words: texts that use the same of them are near, as with a real model.

    The other words count for nothing, so the elements about customers are found with a
    score well above the 0.3 the search asks for, as a real model finds them.
    """

    VOCABULARY = ("customer", "name", "order", "item", "note", "loyalty", "product", "quantity")

    @property
    def provider_type(self) -> str:
        return "words"

    def get_embedding_dimension(self) -> int:
        return len(self.VOCABULARY)

    async def encode(self, texts: list[str]) -> np.ndarray:
        vectors = np.zeros((len(texts), len(self.VOCABULARY)), dtype=np.float32)
        for row, text in enumerate(texts):
            for word in re.findall(r"[a-z]+", text.lower()):
                singular = word.removesuffix("s")
                if singular in self.VOCABULARY:
                    vectors[row, self.VOCABULARY.index(singular)] += 1.0
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        return vectors / np.where(norms == 0, 1, norms)


def _table(name: str, columns: list[str], references: tuple[tuple[str, str, str], ...] = ()) -> TableInfo:
    return TableInfo(
        name=name,
        schema="public",
        columns=[{"name": column, "type": "integer" if column.endswith("_id") else "text"} for column in columns],
        primary_keys=[columns[0]],
        foreign_keys=[{"column": c, "ref_table": t, "ref_column": rc} for c, t, rc in references],
        indexes=[],
        description=f"Table {name}",
    )


def _shop() -> list[TableInfo]:
    """Two tables to keep, and many about customers that rank above them for QUESTION."""
    tables = [
        _table("orders", ["order_id", "customer_id", "ordered_at", "total_amount"]),
        _table(
            "order_items",
            ["order_item_id", "order_id", "product_id", "quantity"],
            (("order_id", "orders", "order_id"),),
        ),
        _table("customers", ["customer_id", "customer_name", "email"]),
        _table("customer_notes", ["note_id", "customer_id", "customer_name", "note"]),
        _table("loyalty_members", ["member_id", "customer_id", "customer_name", "tier"]),
    ]
    tables += [_table(f"customer_archive_{n}", ["customer_id", "customer_name"]) for n in range(30)]
    return tables


EXCLUDED = [table.name for table in _shop() if table.name not in KEPT]


class ShopRepository(SchemaRepositoryPort):
    """The tables of _shop(); records every table it is asked to load one by one."""

    def __init__(self, tables: list[TableInfo] | None = None) -> None:
        self.database_url = URL
        self.schema_name = "public"
        self.tables = tables if tables is not None else _shop()
        self.loaded: list[str] = []

    async def get_tables(self, schema_name: str | None = None) -> list[TableInfo]:
        return list(self.tables)

    async def get_table_info(self, table_name: str, schema_name: str | None = None) -> TableInfo:
        self.loaded.append(table_name)
        return next(table for table in self.tables if table.name == table_name)

    async def search_tables(self, pattern: str) -> list[TableInfo]:
        return []

    async def get_related_tables(self, table_name: str) -> list[TableInfo]:
        # Every table with a customer_id column is related to the others
        return [
            table
            for table in self.tables
            if table.name != table_name and any(column["name"] == "customer_id" for column in table.columns)
        ]

    async def get_schema_metadata(self) -> SchemaMetadata:
        raise NotImplementedError

    async def refresh_schema(self) -> None:
        return None

    async def get_table_sample_data(self, table_name: str, limit: int = 5) -> list[dict[str, Any]]:
        return []

    async def execute_query(self, sql: str, limit: int = 100, timeout_seconds: int = 30) -> dict[str, Any]:
        raise AssertionError("nothing is executed")


class CapturingProvider(AIProviderPort):
    """Answers with fixed SQL and keeps the context of each question."""

    def __init__(self) -> None:
        self.contexts: list[QueryContext] = []

    async def generate_query(self, context: QueryContext) -> QueryResponse:
        self.contexts.append(context)
        return QueryResponse(
            sql="SELECT COUNT(*) FROM orders", explanation="", confidence=0.9, tokens_used=1, provider="capturing"
        )

    async def validate_query(self, sql: str, schema_context: str) -> dict[str, Any]:
        return {"is_valid": True, "errors": [], "warnings": []}

    def get_token_count(self, text: str) -> int:
        return len(text.split())

    def get_max_context_size(self) -> int:
        return 128_000

    @property
    def provider_type(self) -> AIProviderType:
        return AIProviderType.OPENAI


class DictCache:
    """A CachePort kept in a dict, shared by the managers given it."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    async def get(self, key: str) -> Any:  # noqa: ANN401 - the port's type
        return self.values.get(key)

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:  # noqa: ANN401
        self.values[key] = value

    async def clear(self) -> None:
        self.values.clear()


@pytest.fixture
def embeddings_dir(isolated_caches: Path) -> Path:
    return isolated_caches / "embeddings"


def _named(text: str, names: list[str]) -> list[str]:
    """The names of ``names`` that ``text`` holds as whole words."""
    return [name for name in names if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text)]


async def _service(repository: ShopRepository, schema_filters: dict[str, Any] | None) -> QueryGenerationService:
    service = QueryGenerationService(
        ai_provider=CapturingProvider(),
        schema_repository=repository,
        schema_filters=schema_filters,
        embedding_provider=WordEmbeddings(),
    )
    await service.initialize(DatabaseType.POSTGRES)
    return service


async def _assert_only_kept_tables_reach_the_prompt(service: QueryGenerationService) -> None:
    result = await service.generate_sql(QUESTION, DatabaseType.POSTGRES)

    context = service.ai_provider.contexts[-1]
    prompt = OpenAIAdapter(api_key="test-key")._build_prompt(context)
    plan = context.metadata["sql_intent_plan"]
    assert _named(prompt, EXCLUDED) == []
    assert set(re.findall(r"^Table: (\S+)", context.schema_context, flags=re.MULTILINE)) <= set(KEPT)
    assert set(result["metadata"]["relevant_tables"]) <= set(KEPT)
    assert {plan["fact_table"], *plan["supporting_tables"], *plan["metadata"]["candidate_tables"]} <= {*KEPT, None}
    # The tables the filters keep are still found
    assert "orders" in result["metadata"]["relevant_tables"]
    assert service.schema_repository.loaded == []


# ── The issue: an index built without filters, then a run with include_tables ──


@pytest.mark.asyncio
async def test_an_index_built_without_filters_sends_no_excluded_table(embeddings_dir: Path) -> None:
    repository = ShopRepository()
    unfiltered = await _service(repository, None)
    # The index without filters finds the excluded tables first (what 0.2.4 then sent)
    relevant = await unfiltered.schema_manager.find_relevant_tables(QUESTION, DatabaseType.POSTGRES)
    assert _named(" ".join(name for name, _ in relevant), EXCLUDED)
    unfiltered_index = embeddings_dir / _legacy_name()
    index_files = {path.name: path.read_bytes() for path in unfiltered_index.iterdir()}

    filtered = await _service(repository, FILTERS)

    await _assert_only_kept_tables_reach_the_prompt(filtered)
    # The filters have an index of their own; the one without filters is left as it was
    filtered_index = filtered.schema_manager.embedding_manager.index_path
    assert filtered_index.parent == embeddings_dir
    assert filtered_index.name.startswith(f"{_legacy_name()}-")
    assert len(filtered.schema_manager.embedding_manager.id_to_schema) == KEPT_ELEMENTS
    assert {path.name: path.read_bytes() for path in unfiltered_index.iterdir()} == index_files


@pytest.mark.asyncio
async def test_excluded_tables_held_by_the_index_never_reach_the_prompt(
    embeddings_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An index that holds tables the filters exclude, where the filtered run looks for its
    # own: the embedding hits of those tables, of their columns too, are dropped
    repository = ShopRepository()
    await _service(repository, None)
    filtered_index = embeddings_dir / index_directory_name(URL, "public", FILTERS)
    shutil.copytree(embeddings_dir / _legacy_name(), filtered_index)

    # Since 0.2.6 the start removes them from the index (#163); one that could not be
    # brought up to date still holds them
    async def not_synced(
        self: SchemaEmbeddingManager, elements: list[dict[str, Any]], database_type: DatabaseType
    ) -> None:
        return None

    monkeypatch.setattr(SchemaEmbeddingManager, "sync_schema_elements", not_synced)

    filtered = await _service(repository, FILTERS)

    assert len(filtered.schema_manager.embedding_manager.id_to_schema) > KEPT_ELEMENTS
    await _assert_only_kept_tables_reach_the_prompt(filtered)
    context = await filtered.schema_manager.get_optimal_schema_context(QUESTION, DatabaseType.POSTGRES, 50)
    assert _named(context, EXCLUDED) == []
    assert repository.loaded == []


@pytest.mark.asyncio
async def test_a_schema_index_given_to_the_manager_is_searched_within_the_filters(embeddings_dir: Path) -> None:
    repository = ShopRepository()
    words = WordEmbeddings()
    index = SchemaEmbeddingManager(database_url=URL, embedding_provider=words)
    await SchemaManager(repository, embedding_provider=words, embedding_manager=index).initialize(DatabaseType.POSTGRES)

    manager = SchemaManager(repository, embedding_provider=words, embedding_manager=index, schema_filters=FILTERS)
    await manager.initialize(DatabaseType.POSTGRES)

    relevant = await manager.find_relevant_tables(QUESTION, DatabaseType.POSTGRES)
    assert [name for name, _ in relevant] and {name for name, _ in relevant} <= set(KEPT)
    relationships = await manager.get_table_relationships("orders", DatabaseType.POSTGRES)
    assert {relation["name"] for relation in relationships} <= set(KEPT)
    assert repository.loaded == []


# ── Excluded tables take no place among the hits ─────────────────────────


def _elements(tables: list[TableInfo]) -> list[dict[str, Any]]:
    elements = []
    for table in tables:
        elements.append({"type": "table", "name": table.name, "columns": table.columns, "description": table.name})
        elements += [
            {"type": "column", "name": column["name"], "table_name": table.name, "data_type": column["type"]}
            for column in table.columns
        ]
    return elements


@pytest.mark.asyncio
async def test_hits_of_other_tables_take_no_place_among_the_results(tmp_path: Path) -> None:
    words = WordEmbeddings()
    index = SchemaEmbeddingManager(database_url=URL, embedding_provider=words, index_path=tmp_path / "all")
    await index.add_schema_elements(_elements(_shop()), DatabaseType.POSTGRES)

    unfiltered = await index.search_similar("customer name", top_k=TOP_K, min_score=0.0)
    within = await index.search_similar("customer name", top_k=TOP_K, min_score=0.0, only_tables=set(KEPT))

    # Without the filter, the five best are all excluded; with it, five of the kept tables
    assert len(unfiltered) == TOP_K
    assert all(_table_of(element) not in KEPT for element, _ in unfiltered)
    assert len(within) == TOP_K
    assert all(_table_of(element) in KEPT for element, _ in within)
    # Every element of the kept tables is a candidate, as in an index of them alone
    everything = await index.search_similar("customer name", top_k=20, min_score=0.0, only_tables=set(KEPT))
    assert len(everything) == KEPT_ELEMENTS


def _table_of(element: dict[str, Any]) -> str:
    return element["name"] if element["type"] == "table" else element["table_name"]


# ── A cache shared by managers with different filters ─────────────────────


@pytest.mark.asyncio
async def test_a_shared_cache_does_not_give_one_filter_set_the_context_of_another(embeddings_dir: Path) -> None:
    repository = ShopRepository()
    cache = DictCache()
    words = WordEmbeddings()
    unfiltered = SchemaManager(repository, cache=cache, embedding_provider=words)
    await unfiltered.initialize(DatabaseType.POSTGRES)
    assert _named(await unfiltered.get_optimal_schema_context(QUESTION, DatabaseType.POSTGRES, 50), EXCLUDED)

    filtered = SchemaManager(repository, cache=cache, embedding_provider=words, schema_filters=FILTERS)
    await filtered.initialize(DatabaseType.POSTGRES)

    assert _named(await filtered.get_optimal_schema_context(QUESTION, DatabaseType.POSTGRES, 50), EXCLUDED) == []
    assert {name for name, _ in await filtered.find_relevant_tables(QUESTION, DatabaseType.POSTGRES)} <= set(KEPT)


def _caching_service(
    repository: ShopRepository, cache: DictCache, schema_filters: dict[str, Any] | None
) -> QueryGenerationService:
    return QueryGenerationService(
        ai_provider=CapturingProvider(),
        schema_repository=repository,
        cache=cache,
        schema_filters=schema_filters,
        embedding_provider=WordEmbeddings(),
    )


@pytest.mark.asyncio
async def test_a_shared_cache_does_not_give_one_filter_set_the_answer_of_another(embeddings_dir: Path) -> None:
    # The service keeps its answers in the same cache: an answer found among every table
    # is not served to a service whose filters exclude some of them
    repository = ShopRepository()
    cache = DictCache()
    unfiltered = _caching_service(repository, cache, None)
    await unfiltered.initialize(DatabaseType.POSTGRES)
    answer = await unfiltered.generate_sql(QUESTION, DatabaseType.POSTGRES)
    assert _named(" ".join(answer["metadata"]["relevant_tables"]), EXCLUDED)

    filtered = _caching_service(repository, cache, FILTERS)
    await filtered.initialize(DatabaseType.POSTGRES)

    await _assert_only_kept_tables_reach_the_prompt(filtered)
    assert len(filtered.ai_provider.contexts) == 1


@pytest.mark.asyncio
async def test_services_without_filters_still_share_their_cached_answers(embeddings_dir: Path) -> None:
    repository = ShopRepository()
    cache = DictCache()
    first = _caching_service(repository, cache, None)
    await first.initialize(DatabaseType.POSTGRES)
    await first.generate_sql(QUESTION, DatabaseType.POSTGRES)

    second = _caching_service(repository, cache, {"exclude_system_tables": True})
    await second.initialize(DatabaseType.POSTGRES)
    await second.generate_sql(QUESTION, DatabaseType.POSTGRES)

    # Served from the cache, under the key 0.2.4 used
    assert second.ai_provider.contexts == []
    assert [key for key in cache.values if key.startswith("query:")] == [
        f"query:{QUESTION}:postgres:openai:generate_only:2000:0.1:no-semantic-context"
    ]


# ── The index key ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "schema_filters",
    [
        None,
        {},
        {"exclude_system_tables": True},
        {"exclude_tables": [], "exclude_schemas": None},
        {"include_tables": None, "include_schemas": None},
        {"max_tables": 10},  # not a filter SchemaManager reads
    ],
)
def test_without_filters_the_index_keeps_the_name_of_0_2_4(schema_filters: dict[str, Any] | None) -> None:
    assert schema_filters_key(schema_filters) == ""
    assert index_directory_name(URL, "public", schema_filters) == _legacy_name()
    assert index_directory_name(URL, "sales", schema_filters) == _legacy_name(schema="sales")
    assert index_directory_name(URL, "public") == _legacy_name()


DIFFERENT_FILTERS = [
    {"include_tables": ["orders"]},
    {"include_tables": ["orders", "order_items"]},
    {"include_tables": []},  # keeps no table
    {"exclude_tables": ["orders"]},
    {"include_schemas": ["public"]},
    {"exclude_schemas": ["archive"]},
    {"exclude_system_tables": False},
    {"include_tables": ["orders"], "exclude_system_tables": False},
]


def test_filters_that_keep_other_tables_have_an_index_of_their_own() -> None:
    names = [index_directory_name(URL, "public", schema_filters) for schema_filters in DIFFERENT_FILTERS]

    assert len(set(names)) == len(DIFFERENT_FILTERS)
    # Under the name of the database and schema, where `nlp2sql cache` finds them
    assert all(name.startswith(f"{_legacy_name()}-") for name in names)
    assert index_directory_name(URL, "sales", DIFFERENT_FILTERS[0]) != names[0]


def test_the_order_of_the_filters_does_not_count() -> None:
    first = {"include_tables": ["orders", "order_items"], "exclude_tables": ["tmp"], "exclude_system_tables": True}
    second = {"exclude_tables": ["tmp", "tmp"], "include_tables": ["order_items", "orders"]}
    as_tuple = {"include_tables": ("order_items", "orders"), "exclude_tables": {"tmp"}}

    assert schema_filters_key(first) == schema_filters_key(second) == schema_filters_key(as_tuple)
    assert index_directory_name(URL, "public", first) == index_directory_name(URL, "public", second)


def test_the_example_index_does_not_depend_on_the_filters(isolated_caches: Path) -> None:
    store = ExampleStore(embedding_provider=WordEmbeddings(), database_url=URL)

    assert store.index_path == isolated_caches / "examples" / _legacy_name()


# ── The refresh of the tables stays with the index without filters ─────────


@pytest.mark.asyncio
async def test_the_refresh_is_recorded_where_tables_refresh_due_looks(embeddings_dir: Path) -> None:
    # The repository's table cache is one for all filters: so is the record of its refresh
    filtered = SchemaManager(ShopRepository(), embedding_provider=WordEmbeddings(), schema_filters=FILTERS)
    assert tables_refresh_due(URL, "public")

    await filtered.initialize(DatabaseType.POSTGRES)

    assert not tables_refresh_due(URL, "public")
    # In a file of its own since 0.2.6 (#163), not in the metadata of a schema index
    assert [path.name for path in (embeddings_dir / _legacy_name()).iterdir()] == ["refresh_state.json"]
    filtered_index = filtered.embedding_manager.index_path
    assert filtered_index != embeddings_dir / _legacy_name()
    assert not (filtered_index / "refresh_state.json").exists()
    assert "last_refresh" not in read_json(filtered_index / "schema_metadata.json")


# ── nlp2sql cache finds the indexes of every set of filters ────────────────


def test_cache_commands_find_the_indexes_built_with_filters(embeddings_dir: Path) -> None:
    filtered_index = embeddings_dir / index_directory_name(URL, "public", FILTERS)
    other_database = embeddings_dir / index_directory_name(URL.replace("shop", "staging"), "public", FILTERS)
    for directory in (embeddings_dir / _legacy_name(), filtered_index, other_database):
        directory.mkdir(parents=True)
        (directory / "schema_index.faiss").write_bytes(b"x")
        (directory / "schema_metadata.json").write_bytes(b"x")

    found = find_cache_files(URL)
    assert sorted(path.name for path in found.schema_indexes) == sorted([_legacy_name(), filtered_index.name])

    result = CliRunner().invoke(cli, ["cache", "clear", "--embeddings", "--database-url", URL])

    assert result.exit_code == 0, result.output
    assert not filtered_index.exists()
    assert not (embeddings_dir / _legacy_name()).exists()
    assert (other_database / "schema_index.faiss").exists()
