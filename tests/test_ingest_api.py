import asyncio
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fake_postgres import FakePostgresPool
from fastapi.testclient import TestClient

from app.api.deps import get_neo4j, get_postgres
from app.engine.graph.schema import file_node_id, repo_node_id
from app.engine.store.postgres import list_repo_files, upsert_repo_file
from app.engine.store.sources import SourceFile, list_repo_sources, replace_repo_sources
from app.main import create_app


def _assert_error_shape(body: dict) -> None:
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "request_id"}


def test_openapi_shows_batch_ingest_body(ingest_client: TestClient) -> None:
    schema = ingest_client.get("/openapi.json").json()
    post = schema["paths"]["/api/v1/ingest"]["post"]
    request_schema = post["requestBody"]["content"]["application/json"]["schema"]
    assert request_schema["$ref"].endswith("IngestRequest")
    ingest_request = schema["components"]["schemas"]["IngestRequest"]
    assert "repos" in ingest_request["properties"]
    assert ingest_request["properties"]["repos"]["minItems"] == 1
    assert ingest_request["properties"]["repos"]["maxItems"] == 2


def test_ingest_rejects_invalid_repo_count(ingest_client: TestClient) -> None:
    empty = ingest_client.post("/api/v1/ingest", json={"repos": []})
    too_many = ingest_client.post(
        "/api/v1/ingest",
        json={
            "repos": [
                {"git_url": "https://github.com/org/one.git"},
                {"git_url": "https://github.com/org/two.git"},
                {"git_url": "https://github.com/org/three.git"},
            ]
        },
    )

    assert empty.status_code == 422
    assert too_many.status_code == 422
    _assert_error_shape(empty.json())
    _assert_error_shape(too_many.json())
    assert "github.com" not in too_many.text


def test_ingest_rejects_unsafe_urls(ingest_client: TestClient) -> None:
    cases = [
        "file:///tmp/repo.git",
        "https://localhost/org/backend.git",
        "https://192.168.0.20/org/backend.git",
        "https://user:secret@github.com/org/backend.git",
    ]
    for git_url in cases:
        response = ingest_client.post("/api/v1/ingest", json={"repos": [{"git_url": git_url}]})
        assert response.status_code == 400
        _assert_error_shape(response.json())
        assert git_url not in response.text


def test_ingest_creates_job_and_repo_rows(ingest_client: TestClient) -> None:
    response = ingest_client.post(
        "/api/v1/ingest",
        json={
            "repos": [
                {
                    "git_url": "https://github.com/org/backend.git",
                    "branch": "main",
                    "name": "backend",
                },
                {"git_url": "https://github.com/org/frontend.git"},
            ]
        },
    )

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "queued"
    job_id = body["job_id"]

    job = ingest_client.get(f"/api/v1/ingest/{job_id}")
    assert job.status_code == 200
    job_body = job.json()
    assert job_body["job_id"] == job_id
    assert job_body["status"] == "queued"
    assert len(job_body["repos"]) == 2
    assert {repo["stage"] for repo in job_body["repos"]} == {"queued"}
    frontend = next(repo for repo in job_body["repos"] if repo["name"] == "frontend")
    assert frontend["branch"] == ""
    assert frontend["counts"] == {}

    catalog = ingest_client.get("/api/v1/repos")
    assert catalog.status_code == 200
    assert len(catalog.json()["repos"]) == 2


def _mark_status(client: TestClient, repo_id: str, status: str) -> None:
    client.pool.repositories[UUID(repo_id)]["status"] = status


def test_catalog_get_and_delete_one_repo(ingest_client: TestClient) -> None:
    created = ingest_client.post(
        "/api/v1/ingest",
        json={
            "repos": [
                {"git_url": "https://github.com/org/backend.git", "name": "backend"},
                {"git_url": "https://github.com/org/frontend.git", "name": "frontend"},
            ]
        },
    )
    assert created.status_code == 202

    catalog = ingest_client.get("/api/v1/repos").json()["repos"]
    backend = next(repo for repo in catalog if repo["name"] == "backend")
    frontend = next(repo for repo in catalog if repo["name"] == "frontend")
    _mark_status(ingest_client, backend["repo_id"], "ready")
    _mark_status(ingest_client, frontend["repo_id"], "ready")

    fetched = ingest_client.get(f"/api/v1/repos/{backend['repo_id']}")
    assert fetched.status_code == 200
    assert fetched.json()["git_url"] == "https://github.com/org/backend.git"

    deleted = ingest_client.delete(f"/api/v1/repos/{backend['repo_id']}")
    assert deleted.status_code == 204

    missing = ingest_client.get(f"/api/v1/repos/{backend['repo_id']}")
    remaining = ingest_client.get("/api/v1/repos").json()["repos"]
    assert missing.status_code == 404
    assert [repo["repo_id"] for repo in remaining] == [frontend["repo_id"]]


def test_unknown_job_and_repo_return_404(ingest_client: TestClient) -> None:
    missing_id = str(uuid4())
    job = ingest_client.get(f"/api/v1/ingest/{missing_id}")
    repo = ingest_client.get(f"/api/v1/repos/{missing_id}")
    deleted = ingest_client.delete(f"/api/v1/repos/{missing_id}")

    assert job.status_code == 404
    assert repo.status_code == 404
    assert deleted.status_code == 404
    _assert_error_shape(job.json())


def test_ingest_requires_postgres(client: TestClient) -> None:
    response = client.post(
        "/api/v1/ingest",
        json={"repos": [{"git_url": "https://github.com/org/backend.git"}]},
    )

    assert response.status_code == 503
    body = response.json()
    _assert_error_shape(body)
    assert body["error"]["message"] == "Postgres is not configured"


def test_overlap_ingest_is_rejected(ingest_client: TestClient) -> None:
    payload = {"repos": [{"git_url": "https://github.com/org/backend.git", "name": "backend"}]}
    first = ingest_client.post("/api/v1/ingest", json=payload)
    second = ingest_client.post("/api/v1/ingest", json=payload)

    assert first.status_code == 202
    assert second.status_code == 409
    _assert_error_shape(second.json())
    assert second.json()["error"]["message"] == "Repository ingest is already running"
    assert "github.com" not in second.text
    assert len(ingest_client.get("/api/v1/repos").json()["repos"]) == 1


def test_reingest_ready_repo_reuses_repo_id(ingest_client: TestClient) -> None:
    payload = {"repos": [{"git_url": "https://github.com/org/backend.git", "name": "backend"}]}
    first = ingest_client.post("/api/v1/ingest", json=payload)
    assert first.status_code == 202
    repo_id = ingest_client.get("/api/v1/repos").json()["repos"][0]["repo_id"]
    _mark_status(ingest_client, repo_id, "ready")

    second = ingest_client.post("/api/v1/ingest", json=payload)
    catalog = ingest_client.get("/api/v1/repos").json()["repos"]

    assert second.status_code == 202
    assert len(catalog) == 1
    assert catalog[0]["repo_id"] == repo_id
    assert catalog[0]["status"] == "queued"


def test_delete_removes_graph_files_and_workspaces(ingest_client: TestClient) -> None:
    created = ingest_client.post(
        "/api/v1/ingest",
        json={
            "repos": [
                {"git_url": "https://github.com/org/backend.git", "name": "backend"},
                {"git_url": "https://github.com/org/frontend.git", "name": "frontend"},
            ]
        },
    )
    assert created.status_code == 202
    job_id = created.json()["job_id"]
    catalog = ingest_client.get("/api/v1/repos").json()["repos"]
    backend = next(repo for repo in catalog if repo["name"] == "backend")
    frontend = next(repo for repo in catalog if repo["name"] == "frontend")
    backend_id = backend["repo_id"]
    frontend_id = frontend["repo_id"]
    _mark_status(ingest_client, backend_id, "ready")
    _mark_status(ingest_client, frontend_id, "ready")

    ingest_client.driver.add_node(
        repo_id=backend_id, node_id=repo_node_id(backend_id), labels=["Repo"]
    )
    ingest_client.driver.add_node(
        repo_id=backend_id,
        node_id=file_node_id(backend_id, "app.py"),
        labels=["File"],
    )
    ingest_client.driver.add_node(
        repo_id=frontend_id, node_id=repo_node_id(frontend_id), labels=["Repo"]
    )
    asyncio.run(
        upsert_repo_file(
            ingest_client.pool, UUID(backend_id), "app.py", language="python"
        )
    )
    asyncio.run(
        upsert_repo_file(
            ingest_client.pool, UUID(frontend_id), "src/index.ts", language="typescript"
        )
    )

    source = SourceFile("app.py", "code", "python", 1, "a = 1\n")
    for repo_id in (backend_id, frontend_id):
        asyncio.run(replace_repo_sources(ingest_client.pool, UUID(repo_id), [source]))

    workspace = Path("data/workspaces")
    leftover = workspace / "old-job" / backend_id
    current = workspace / job_id / backend_id
    other = workspace / job_id / frontend_id
    leftover.mkdir(parents=True)
    current.mkdir(parents=True)
    other.mkdir(parents=True)
    (leftover / "README.md").write_text("old\n", encoding="utf-8")
    (current / "README.md").write_text("new\n", encoding="utf-8")
    (other / "README.md").write_text("keep\n", encoding="utf-8")

    deleted = ingest_client.delete(f"/api/v1/repos/{backend_id}")

    assert deleted.status_code == 204
    assert ingest_client.get(f"/api/v1/repos/{backend_id}").status_code == 404
    remaining = ingest_client.get("/api/v1/repos").json()["repos"]
    assert [repo["repo_id"] for repo in remaining] == [frontend_id]
    assert {node["repo_id"] for node in ingest_client.driver.nodes} == {frontend_id}
    assert asyncio.run(list_repo_files(ingest_client.pool, UUID(backend_id))) == []
    assert asyncio.run(list_repo_files(ingest_client.pool, UUID(frontend_id)))
    assert asyncio.run(list_repo_sources(ingest_client.pool, UUID(backend_id))) == []
    assert asyncio.run(list_repo_sources(ingest_client.pool, UUID(frontend_id)))
    assert not leftover.exists()
    assert not current.exists()
    assert other.is_dir()
    assert not (workspace / "old-job").exists()


def test_delete_rejects_running_repo(ingest_client: TestClient) -> None:
    created = ingest_client.post(
        "/api/v1/ingest",
        json={"repos": [{"git_url": "https://github.com/org/backend.git", "name": "backend"}]},
    )
    assert created.status_code == 202
    repo_id = ingest_client.get("/api/v1/repos").json()["repos"][0]["repo_id"]

    deleted = ingest_client.delete(f"/api/v1/repos/{repo_id}")

    assert deleted.status_code == 409
    _assert_error_shape(deleted.json())
    assert ingest_client.get(f"/api/v1/repos/{repo_id}").status_code == 200


def test_delete_keeps_catalog_when_graph_delete_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _skip_pipeline(*_args: object, **_kwargs: object) -> None:
        return None

    class _FailingDriver:
        def session(self, database: str | None = None) -> None:
            raise RuntimeError("neo4j down")

    monkeypatch.setattr("app.modules.ingest.router.run_ingest_pipeline", _skip_pipeline)
    app = create_app()
    pool = FakePostgresPool()
    app.dependency_overrides[get_postgres] = lambda: SimpleNamespace(pool=pool)
    app.dependency_overrides[get_neo4j] = lambda: SimpleNamespace(
        driver=_FailingDriver(), database="neo4j"
    )
    with TestClient(app) as client:
        created = client.post(
            "/api/v1/ingest",
            json={"repos": [{"git_url": "https://github.com/org/backend.git"}]},
        )
        assert created.status_code == 202
        repo_id = client.get("/api/v1/repos").json()["repos"][0]["repo_id"]
        pool.repositories[UUID(repo_id)]["status"] = "ready"

        deleted = client.delete(f"/api/v1/repos/{repo_id}")

        assert deleted.status_code == 503
        _assert_error_shape(deleted.json())
        assert deleted.json()["error"]["message"] == "Neo4j graph delete failed"
        assert client.get(f"/api/v1/repos/{repo_id}").status_code == 200
