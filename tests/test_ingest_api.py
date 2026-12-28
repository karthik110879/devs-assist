from uuid import uuid4

from fastapi.testclient import TestClient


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
