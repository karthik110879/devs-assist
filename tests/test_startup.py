import asyncio

import pytest
from fake_postgres import FakePostgresPool
from fakes import FakeConnector
from fastapi.testclient import TestClient
from test_agent_loop import _never
from test_query_runner import Runs

from app.connectors.registry import ConnectorRegistry
from app.engine.store.conversations import INTERRUPTED_QUERY
from app.engine.store.postgres import create_ingest_job, get_job
from app.main import create_app


def _registry(pool: object, monkeypatch: pytest.MonkeyPatch) -> ConnectorRegistry:
    postgres = FakeConnector(ok=True, name="postgres")
    postgres.pool = pool
    neo4j = FakeConnector(ok=True, name="neo4j")
    neo4j.driver = None
    registry = ConnectorRegistry()
    registry.register(postgres)
    registry.register(neo4j)
    monkeypatch.setattr("app.main.build_registry", lambda _settings: registry)
    return registry


def _start_app_with(pool: object, monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(pool, monkeypatch)
    with TestClient(create_app()) as client:
        assert client.get("/api/v1/health/live").status_code == 200


def test_startup_fails_interrupted_ingest(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = FakePostgresPool()
    job_id = asyncio.run(
        create_ingest_job(pool, [{"git_url": "https://github.com/org/backend.git"}])
    )

    _start_app_with(pool, monkeypatch)

    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    assert job["status"] == "failed"
    assert job["repos"][0]["status"] == "failed"


def test_startup_survives_cleanup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    async def _boom(pool: object) -> int:
        calls.append(pool)
        raise RuntimeError("boom")

    monkeypatch.setattr("app.main.fail_interrupted_ingests", _boom)
    pool = FakePostgresPool()

    _start_app_with(pool, monkeypatch)

    assert calls == [pool]


def test_startup_fails_interrupted_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    runs = Runs()
    _start_app_with(runs.pool, monkeypatch)
    assert (runs.row["status"], runs.row["error"]) == ("failed", INTERRUPTED_QUERY)


def test_shutdown_marks_a_running_query(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = _registry(None, monkeypatch)
    app = create_app()
    runs = Runs(_never)

    async def begin() -> None:
        app.state.query_runner = runs.runner
        runs.start()
        while not runs.model.requests:
            await asyncio.sleep(0.005)

    with TestClient(app) as client:
        registry.get("postgres").pool = runs.pool
        client.portal.call(begin)
        assert runs.row["status"] == "running"
    assert (runs.row["status"], runs.row["error"]) == ("failed", INTERRUPTED_QUERY)
