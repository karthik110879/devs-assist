from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from fake_neo4j import FakeNeo4jDriver
from fake_postgres import FakePostgresPool
from fakes import FakeConnector
from fastapi.testclient import TestClient

from app.api.deps import get_neo4j, get_postgres, get_registry
from app.connectors.registry import ConnectorRegistry
from app.core.config import get_settings
from app.main import create_app

_OPTIONAL_ENV = (
    "NEO4J_URI",
    "NEO4J_USERNAME",
    "NEO4J_PASSWORD",
    "NEO4J_DATABASE",
    "NEO4J_TLS_CA_FILE",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_DB",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "EMBEDDING_MODEL",
    "EMBEDDING_DIMENSIONS",
    "GIT_CLONE_TIMEOUT_SECONDS",
    "GIT_CLONE_MAX_BYTES",
    "INGEST_WORKSPACE_DIR",
    "INGEST_KEEP_WORKSPACE",
    "INGEST_FILE_MAX_BYTES",
    "INGEST_CHUNK_MAX_CHARS",
    "LLM_PROVIDER",
    "LLM_MODEL",
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "LLM_REASONING_EFFORT",
    "LLM_MAX_OUTPUT_TOKENS",
    "LLM_REQUESTS_PER_MINUTE",
    "LLM_REQUESTS_PER_DAY",
    "QUERY_ANSWER_MAX_REQUESTS",
    "QUERY_ANSWER_MAX_TOOL_CALLS",
    "QUERY_ANSWER_MAX_SECONDS",
    "QUERY_ANSWER_REVIEW_ROUNDS",
    "QUERY_PLAN_MAX_REQUESTS",
    "QUERY_PLAN_MAX_TOOL_CALLS",
    "QUERY_PLAN_MAX_SECONDS",
    "QUERY_PLAN_REVIEW_ROUNDS",
    "QUERY_MAX_TOKENS",
    "QUERY_MAX_CONTEXT_TOKENS",
    "QUERY_MAX_CONCURRENT",
)


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_NAME", "devs-assist")
    for key in _OPTIONAL_ENV:
        monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _client_for(connector: FakeConnector | None = None) -> Iterator[TestClient]:
    app = create_app()
    if connector is not None:
        registry = ConnectorRegistry()
        registry.register(connector)
        app.dependency_overrides[get_registry] = lambda: registry
    with TestClient(app) as client:
        yield client


@pytest.fixture
def client() -> Iterator[TestClient]:
    yield from _client_for()


@pytest.fixture
def ready_ok_client() -> Iterator[TestClient]:
    yield from _client_for(FakeConnector(ok=True))


@pytest.fixture
def ready_fail_client() -> Iterator[TestClient]:
    yield from _client_for(FakeConnector(ok=False))


@pytest.fixture
def ingest_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    async def _skip_pipeline(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "app.modules.ingest.router.run_ingest_pipeline",
        _skip_pipeline,
    )
    app = create_app()
    pool = FakePostgresPool()
    driver = FakeNeo4jDriver()
    app.dependency_overrides[get_postgres] = lambda: SimpleNamespace(pool=pool)
    app.dependency_overrides[get_neo4j] = lambda: SimpleNamespace(
        driver=driver, database="neo4j"
    )
    with TestClient(app) as client:
        client.pool = pool
        client.driver = driver
        yield client
