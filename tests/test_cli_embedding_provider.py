"""`--embedding-provider` in `nlp2sql query` and `nlp2sql benchmark` (#107).

On 0.2.4 both commands passed no embedding provider for `none`, as `query` does for `auto`,
so `none` turned nothing off: the schema was embedded by sentence-transformers when it was
installed, and without it few-shot examples went to OpenAI's embeddings API with
OPENAI_API_KEY. `benchmark` with its default, `auto`, asked for local embeddings, and every
target failed before any call on an install without sentence-transformers.

The commands run against an in-memory PostgreSQL (tests/fakes/fake_postgres.py) and a local
fake of the OpenAI API (tests/fakes/fake_openai.py), which also answers embeddings: an
embedding request lands there, never at OpenAI. sentence-transformers is either missing, or
replaced by a fake adapter that records what it embeds.
"""

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import psycopg2
import pytest
from click.testing import CliRunner, Result
from conftest import MockAIProvider, MockEmbeddingProvider
from fakes.fake_openai import FakeOpenAI
from fakes.fake_postgres import FakePostgres

import nlp2sql
from nlp2sql import create_and_initialize_service, create_query_service
from nlp2sql.adapters import local_embedding_adapter, openai_embedding_adapter
from nlp2sql.cli import benchmark_embedding_provider_type, cli
from nlp2sql.config.settings import Settings, settings
from nlp2sql.utils.artifact_loader import create_example_store_from_payload

POSTGRES_URL = "postgresql://reader:s3cret@db.example.com:5432/shop"
ENVIRONMENT_KEY = "sk-dummy-key-from-the-environment"
LOCAL_MODEL = "llama3.2"
EXAMPLES = [{"question": "How many users?", "sql": "SELECT COUNT(*) FROM users"}]
EXAMPLES_IGNORED = "Few-shot examples ignored: no embedding provider is available."


class RecordingEmbeddings(MockEmbeddingProvider):
    """Records the texts it embeds."""

    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []

    async def encode(self, texts: list[str]) -> np.ndarray:
        self.texts.extend(texts)
        return await super().encode(texts)


@pytest.fixture
def shop(monkeypatch: pytest.MonkeyPatch) -> FakePostgres:
    fake = FakePostgres(tables={"public": ["users"]})
    monkeypatch.setattr(psycopg2, "connect", fake.connect)
    return fake


@pytest.fixture
def cli_warnings(monkeypatch: pytest.MonkeyPatch, isolated_caches: Path) -> None:
    """The CLI's default log level, WARNING, whatever NLP2SQL_LOG_LEVEL the shell or a .env sets.

    ``isolated_caches`` moves to a directory without a ``.env``.
    """
    monkeypatch.delenv("NLP2SQL_LOG_LEVEL", raising=False)
    monkeypatch.setattr("nlp2sql.cli.settings", Settings())


@pytest.fixture
def environment_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """An OPENAI_API_KEY in the environment, as a shell exports one."""
    monkeypatch.setenv("OPENAI_API_KEY", ENVIRONMENT_KEY)
    monkeypatch.setattr(settings, "openai_api_key", ENVIRONMENT_KEY)


@pytest.fixture
def no_local_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """sentence-transformers is not installed, as after `pip install nlp2sql`."""
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)


@pytest.fixture
def local_model(monkeypatch: pytest.MonkeyPatch) -> list[RecordingEmbeddings]:
    """sentence-transformers is installed: each local adapter built, as a fake that records."""
    built: list[RecordingEmbeddings] = []

    class FakeLocalEmbeddingAdapter(RecordingEmbeddings):
        def __init__(self, model_name: str = "all-MiniLM-L6-v2") -> None:
            super().__init__()
            built.append(self)

    monkeypatch.setattr(local_embedding_adapter, "LocalEmbeddingAdapter", FakeLocalEmbeddingAdapter)
    return built


@pytest.fixture
def openai_embeddings(monkeypatch: pytest.MonkeyPatch, fake_openai: FakeOpenAI) -> list[str | None]:
    """The key of each OpenAI embedding provider built. Its requests would go to the fake API."""
    built: list[str | None] = []
    real_adapter = openai_embedding_adapter.OpenAIEmbeddingAdapter

    class RecordingOpenAIEmbeddingAdapter(real_adapter):
        def __init__(self, api_key: str, model: str = "text-embedding-3-small") -> None:
            built.append(api_key)
            super().__init__(api_key=api_key, model=model)

    monkeypatch.setattr(openai_embedding_adapter, "OpenAIEmbeddingAdapter", RecordingOpenAIEmbeddingAdapter)
    return built


def _query(*args: str) -> Result:
    return CliRunner().invoke(
        cli, ["query", "--database-url", POSTGRES_URL, "--question", "How many users are there?", *args]
    )


def _benchmark(endpoint: FakeOpenAI, directory: Path, *args: str) -> Result:
    """One question, once, against the fake endpoint alone."""
    questions = directory / "questions.txt"
    questions.write_text("How many users are there?\n")
    return CliRunner().invoke(
        cli,
        [
            "benchmark", "--database-url", POSTGRES_URL, "--base-url", endpoint.base_url, "--model", LOCAL_MODEL,
            "--questions", str(questions), "--iterations", "1", *args,
        ],
    )  # fmt: skip


def _embedded(adapters: list[RecordingEmbeddings]) -> list[str]:
    return [text for adapter in adapters for text in adapter.texts]


# ── query ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "examples",
    [
        pytest.param([], id="without-examples"),
        pytest.param(["--examples-json", json.dumps(EXAMPLES)], id="with-examples"),
    ],
)
@pytest.mark.usefixtures("shop", "cli_warnings")
def test_query_none_builds_no_local_embeddings(
    fake_openai: FakeOpenAI, local_model: list[RecordingEmbeddings], examples: list[str]
) -> None:
    result = _query("--api-key", "sk-test", "--embedding-provider", "none", *examples)

    assert result.exit_code == 0, result.output
    assert local_model == []
    assert fake_openai.calls("embedding") == 0
    assert fake_openai.calls("generate") == 1


@pytest.mark.usefixtures("shop", "isolated_caches")
def test_query_auto_still_embeds_the_schema_locally(
    fake_openai: FakeOpenAI, local_model: list[RecordingEmbeddings]
) -> None:
    # The fake adapter stands in for sentence-transformers: with it, auto embeds the schema
    result = _query("--api-key", "sk-test")

    assert result.exit_code == 0, result.output
    assert any("users" in text for text in _embedded(local_model))
    assert fake_openai.calls("embedding") == 0


@pytest.mark.usefixtures("shop", "cli_warnings", "no_local_model", "environment_key")
def test_query_none_ignores_examples_instead_of_sending_them_to_openai(
    fake_openai: FakeOpenAI, openai_embeddings: list[str | None]
) -> None:
    # Chat on a local endpoint, OPENAI_API_KEY set and no local model: 0.2.4 embedded the
    # examples with OpenAI, using that key
    result = _query(
        "--base-url", fake_openai.base_url, "--model", LOCAL_MODEL,
        "--embedding-provider", "none", "--examples-json", json.dumps(EXAMPLES),
    )  # fmt: skip

    assert result.exit_code == 0, result.output
    assert EXAMPLES_IGNORED in result.stderr
    assert openai_embeddings == []
    assert fake_openai.calls("embedding") == 0
    assert fake_openai.calls("generate") == 1


@pytest.mark.parametrize(
    ("choice", "expected"),
    [("auto", None), ("local", "local"), ("openai", "openai"), ("none", "none")],
)
def test_query_passes_none_on_and_leaves_auto_to_the_library(
    monkeypatch: pytest.MonkeyPatch, choice: str, expected: str | None
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", ENVIRONMENT_KEY)
    service = MagicMock()
    service.generate_sql = AsyncMock(return_value={"sql": "SELECT 1", "confidence": 0.9, "tokens_used": 1})
    with (
        patch("nlp2sql.cli.create_and_initialize_service", new_callable=AsyncMock, return_value=service) as create,
        patch("nlp2sql.cli.create_example_store_from_payload", new_callable=AsyncMock, return_value=None) as store,
    ):
        result = _query("--embedding-provider", choice, "--examples-json", json.dumps(EXAMPLES))

    assert result.exit_code == 0, result.output
    assert create.await_args.kwargs["embedding_provider_type"] == expected
    assert store.await_args.kwargs["embedding_provider_type"] == expected


# ── benchmark ───────────────────────────────────────────────────────────


@pytest.mark.usefixtures("shop", "isolated_caches", "no_local_model")
def test_benchmark_measures_by_default_without_sentence_transformers(fake_openai: FakeOpenAI, tmp_path: Path) -> None:
    # 0.2.4: "[ERROR] OpenAI-compatible endpoint failed: sentence-transformers is not installed"
    result = _benchmark(fake_openai, tmp_path)

    assert result.exit_code == 0, result.output
    assert "sentence-transformers is not installed" not in result.output
    assert fake_openai.calls("generate") == 1
    assert fake_openai.calls("embedding") == 0


@pytest.mark.parametrize("choice", ["auto", "none"])
@pytest.mark.usefixtures("shop", "cli_warnings", "no_local_model", "environment_key")
def test_benchmark_ignores_examples_instead_of_sending_them_to_openai(
    fake_openai: FakeOpenAI, openai_embeddings: list[str | None], tmp_path: Path, choice: str
) -> None:
    result = _benchmark(fake_openai, tmp_path, "--embedding-provider", choice, "--examples-json", json.dumps(EXAMPLES))

    assert result.exit_code == 0, result.output
    assert EXAMPLES_IGNORED in result.stderr
    assert openai_embeddings == []
    assert fake_openai.calls("embedding") == 0
    assert fake_openai.calls("generate") == 1


@pytest.mark.usefixtures("shop", "isolated_caches")
def test_benchmark_auto_still_uses_local_embeddings_when_installed(
    fake_openai: FakeOpenAI, local_model: list[RecordingEmbeddings], tmp_path: Path
) -> None:
    result = _benchmark(fake_openai, tmp_path, "--examples-json", json.dumps(EXAMPLES))

    embedded = _embedded(local_model)
    assert result.exit_code == 0, result.output
    assert any("users" in text for text in embedded)
    assert any("How many users?" in text for text in embedded)
    assert fake_openai.calls("embedding") == 0
    assert fake_openai.calls("generate") == 1


@pytest.mark.usefixtures("shop", "cli_warnings", "local_model")
def test_benchmark_none_builds_no_local_embeddings(
    fake_openai: FakeOpenAI, local_model: list[RecordingEmbeddings], tmp_path: Path
) -> None:
    result = _benchmark(fake_openai, tmp_path, "--embedding-provider", "none", "--examples-json", json.dumps(EXAMPLES))

    assert result.exit_code == 0, result.output
    assert EXAMPLES_IGNORED in result.stderr
    assert local_model == []
    assert fake_openai.calls("generate") == 1


@pytest.mark.parametrize(
    ("choice", "expected"),
    [("auto", "none"), ("local", "local"), ("openai", "openai"), ("none", "none")],
)
@pytest.mark.usefixtures("no_local_model")
def test_benchmark_auto_is_none_without_sentence_transformers(choice: str, expected: str) -> None:
    assert benchmark_embedding_provider_type(choice) == expected


@pytest.mark.usefixtures("local_model")
def test_benchmark_auto_is_local_with_sentence_transformers() -> None:
    assert benchmark_embedding_provider_type("auto") == "local"


# ── The library underneath ──────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_caches")
async def test_create_and_initialize_service_takes_none_as_no_embeddings(
    shop: FakePostgres, local_model: list[RecordingEmbeddings]
) -> None:
    # Not a documented value: create_embedding_provider() still refuses it
    with pytest.raises(ValueError, match="Unknown embedding provider: none"):
        nlp2sql.create_embedding_provider("none")

    initialized = await create_and_initialize_service(
        POSTGRES_URL, ai_provider=MockAIProvider(), embedding_provider_type="none"
    )
    built = create_query_service(POSTGRES_URL, ai_provider=MockAIProvider(), embedding_provider_type="none")

    assert initialized.schema_manager.embedding_provider is None
    assert built.schema_manager.embedding_provider is None
    assert local_model == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_caches", "environment_key")
async def test_the_example_store_of_none_is_no_store(
    shop: FakePostgres,
    local_model: list[RecordingEmbeddings],
    openai_embeddings: list[str | None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = await create_example_store_from_payload(
        examples=EXAMPLES, database_url=POSTGRES_URL, schema_name="public", embedding_provider_type="none"
    )

    assert store is None
    assert [record.getMessage() for record in caplog.records if record.name == "nlp2sql.utils.artifact_loader"] == [
        f"{EXAMPLES_IGNORED} count=1"
    ]
    assert local_model == []
    assert openai_embeddings == []
    assert shop.connections == 0
