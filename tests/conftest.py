"""Shared fixtures for nlp2sql tests."""

import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import pytest_asyncio

from nlp2sql.core.entities import DatabaseType
from nlp2sql.ports.ai_provider import AIProviderPort, AIProviderType, QueryContext, QueryResponse
from nlp2sql.ports.embedding_provider import EmbeddingProviderPort

# ---------------------------------------------------------------------------
# Configuration — override via env vars
# ---------------------------------------------------------------------------

POSTGRES_HOST = os.getenv("NLP2SQL_TEST_POSTGRES_HOST", "localhost")
POSTGRES_PORT = os.getenv("NLP2SQL_TEST_POSTGRES_PORT", "5432")
POSTGRES_USER = os.getenv("NLP2SQL_TEST_POSTGRES_USER", "testuser")
POSTGRES_PASS = os.getenv("NLP2SQL_TEST_POSTGRES_PASS", "testpass")
POSTGRES_DB = os.getenv("NLP2SQL_TEST_POSTGRES_DB", "testdb")

POSTGRES_URL = f"postgresql://{POSTGRES_USER}:{POSTGRES_PASS}@{POSTGRES_HOST}:{POSTGRES_PORT}/{POSTGRES_DB}"

# MySQL and MariaDB from docker/docker-compose.yml, loaded with docker/mysql/init-schema.sql.
# NLP2SQL_TEST_MYSQL_SERVERS picks the servers to test ("mysql", "mariadb" or both).
MYSQL_HOST = os.getenv("NLP2SQL_TEST_MYSQL_HOST", "127.0.0.1")
MYSQL_USER = os.getenv("NLP2SQL_TEST_MYSQL_USER", "testuser")
MYSQL_PASS = os.getenv("NLP2SQL_TEST_MYSQL_PASS", "testpass")
MYSQL_DB = os.getenv("NLP2SQL_TEST_MYSQL_DB", "testdb")
MYSQL_PORTS = {
    "mysql": os.getenv("NLP2SQL_TEST_MYSQL_PORT", "3306"),
    "mariadb": os.getenv("NLP2SQL_TEST_MARIADB_PORT", "3307"),
}
MYSQL_SERVERS = [
    server.strip()
    for server in os.getenv("NLP2SQL_TEST_MYSQL_SERVERS", "mysql,mariadb").split(",")
    if server.strip() in MYSQL_PORTS
]
# testuser may use testdb only. Tests that need a database of their own create it, and
# remove it, as root: the root password of docker/docker-compose.yml and of CI.
MYSQL_ROOT_USER = os.getenv("NLP2SQL_TEST_MYSQL_ROOT_USER", "root")
MYSQL_ROOT_PASS = os.getenv("NLP2SQL_TEST_MYSQL_ROOT_PASS", "rootpass")

# Expected tables from docker/init-schema.sql
EXPECTED_TABLES = {
    "stores",
    "marketing_channels",
    "users",
    "categories",
    "products",
    "orders",
    "order_items",
    "reviews",
    "daily_channel_metrics",
}


# ---------------------------------------------------------------------------
# Mock providers — no external API calls
# ---------------------------------------------------------------------------


class MockEmbeddingProvider(EmbeddingProviderPort):
    """Deterministic embedding provider for testing (384-dim)."""

    def __init__(self, dimension: int = 384) -> None:
        self._dimension = dimension
        self._provider_type = "mock"

    @property
    def provider_type(self) -> str:
        return self._provider_type

    def get_embedding_dimension(self) -> int:
        return self._dimension

    async def encode(self, texts: list[str]) -> np.ndarray:
        rng = np.random.default_rng(seed=42)
        embeddings = rng.standard_normal((len(texts), self._dimension)).astype(np.float32)
        norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
        return embeddings / norms


class MockAIProvider(AIProviderPort):
    """AI provider that returns deterministic SQL without API calls."""

    def __init__(self, default_sql: str = "SELECT COUNT(*) FROM users") -> None:
        self._default_sql = default_sql

    async def generate_query(self, context: QueryContext) -> QueryResponse:
        return QueryResponse(
            sql=self._default_sql,
            explanation="Mock explanation for testing.",
            confidence=0.95,
            tokens_used=100,
            provider="mock",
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


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def postgres_url() -> str:
    return POSTGRES_URL


@pytest.fixture
def mock_embedding_provider() -> MockEmbeddingProvider:
    return MockEmbeddingProvider()


@pytest.fixture
def mock_ai_provider() -> MockAIProvider:
    return MockAIProvider()


async def _postgres_is_reachable(url: str) -> bool:
    """Return True if the Docker postgres is accepting connections."""
    try:
        from nlp2sql.adapters.postgres_repository import PostgreSQLRepository

        repo = PostgreSQLRepository(url)
        await repo.initialize()
        return True
    except Exception:
        return False


def require_integration() -> bool:
    """Whether integration prerequisites must be present rather than skipped.

    When ``NLP2SQL_REQUIRE_INTEGRATION`` is truthy (set in CI), integration
    fixtures must FAIL instead of skip when their backend is unreachable, so a
    misconfigured service container goes red rather than green-via-skip.
    """
    return os.getenv("NLP2SQL_REQUIRE_INTEGRATION", "").strip().lower() in ("1", "true", "yes")


@pytest_asyncio.fixture
async def postgres_available(postgres_url: str) -> str:
    """Skip (or, in CI, fail) the test if Docker postgres is not running."""
    reachable = await _postgres_is_reachable(postgres_url)
    if not reachable:
        message = f"PostgreSQL not reachable at {postgres_url}"
        if require_integration():
            pytest.fail(f"{message} (NLP2SQL_REQUIRE_INTEGRATION set — refusing to skip)")
        pytest.skip(message)
    return postgres_url


def _mysql_is_reachable(url: str) -> str | None:
    """None if the server at ``url`` accepts a connection, else why it does not."""
    from urllib.parse import urlsplit

    try:
        import pymysql
    except ImportError:
        return "PyMySQL is not installed (pip install 'nlp2sql[mysql]')"

    parts = urlsplit(url)
    try:
        pymysql.connect(
            host=parts.hostname,
            port=parts.port,
            user=parts.username,
            password=parts.password,
            database=parts.path.lstrip("/"),
            connect_timeout=3,
        ).close()
    except pymysql.MySQLError as error:
        return f"{type(error).__name__}: {error.args[0] if error.args else ''}"
    return None


@pytest.fixture(params=MYSQL_SERVERS)
def mysql_available(request: pytest.FixtureRequest) -> str:
    """URL of each MySQL-family test server. Skip (or, in CI, fail) if it is not running."""
    server = request.param
    url = f"{server}://{MYSQL_USER}:{MYSQL_PASS}@{MYSQL_HOST}:{MYSQL_PORTS[server]}/{MYSQL_DB}"
    problem = _mysql_is_reachable(url)
    if problem:
        message = f"{server} not reachable at {MYSQL_HOST}:{MYSQL_PORTS[server]}: {problem}"
        if require_integration():
            pytest.fail(f"{message} (NLP2SQL_REQUIRE_INTEGRATION set — refusing to skip)")
        pytest.skip(message)
    return url


@pytest.fixture
def fake_openai(monkeypatch: pytest.MonkeyPatch):
    """Point the real OpenAI SDK at a local fake API (see tests/fakes/fake_openai.py)."""
    from fakes.fake_openai import FakeOpenAI

    fake = FakeOpenAI().start()
    monkeypatch.setenv("OPENAI_BASE_URL", fake.base_url)
    yield fake
    fake.stop()


@pytest.fixture
def fake_gemini(monkeypatch: pytest.MonkeyPatch):
    """Point the real google-genai SDK at a local fake API (see tests/fakes/fake_gemini.py)."""
    from fakes.fake_gemini import FakeGemini

    fake = FakeGemini().start()
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", fake.base_url)
    yield fake
    fake.stop()


@pytest.fixture
def fake_anthropic(monkeypatch: pytest.MonkeyPatch):
    """Point the real Anthropic SDK at a local fake API (see tests/fakes/fake_anthropic.py)."""
    from fakes.fake_anthropic import FakeAnthropic

    fake = FakeAnthropic().start()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", fake.base_url)
    yield fake
    fake.stop()


@pytest.fixture
def isolated_caches(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """Keep schema indexes, table caches and example indexes out of the working tree."""
    monkeypatch.setenv("NLP2SQL_EMBEDDINGS_DIR", str(tmp_path / "embeddings"))
    monkeypatch.setenv("NLP2SQL_EXAMPLES_DIR", str(tmp_path / "examples"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


GENERATION_VARIABLES = ("NLP2SQL_MAX_TOKENS", "NLP2SQL_TEMPERATURE")


@pytest.fixture
def generation_environment(
    monkeypatch: pytest.MonkeyPatch, isolated_caches: Path
) -> Callable[[dict[str, str] | None], None]:
    """Set NLP2SQL_MAX_TOKENS and NLP2SQL_TEMPERATURE as a shell does before a command starts.

    Settings reads the environment once, when nlp2sql is imported, so the CLI, the query
    service and ``resolve_max_tokens`` (the budget of questions, ``explain()`` and the LLM
    review) are given Settings read again. Both variables start unset, whatever the shell
    running the tests exports, and ``isolated_caches`` moves to a directory without a ``.env``.
    Call the fixture's value with the variables to set.
    """
    from nlp2sql.config.settings import Settings

    def set_environment(variables: dict[str, str] | None = None) -> None:
        for name in GENERATION_VARIABLES:
            monkeypatch.delenv(name, raising=False)
        for name, value in (variables or {}).items():
            monkeypatch.setenv(name, value)
        settings = Settings()
        monkeypatch.setattr("nlp2sql.cli.settings", settings)
        monkeypatch.setattr("nlp2sql.services.query_service.settings", settings)
        monkeypatch.setattr("nlp2sql.utils.helpers.settings", settings)

    set_environment()
    return set_environment


@pytest.fixture(autouse=True)
def restore_nlp2sql_logger():
    """The CLI attaches a stderr handler to the "nlp2sql" logger; keep it from leaking across tests."""
    logger = logging.getLogger("nlp2sql")
    handlers, level = list(logger.handlers), logger.level
    yield
    logger.handlers[:] = handlers
    logger.setLevel(level)
