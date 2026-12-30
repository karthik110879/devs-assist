import asyncio
import shutil
from pathlib import Path
from uuid import UUID

import pytest
from fake_embed import FakeEmbedder
from fake_neo4j import FakeNeo4jDriver
from fake_postgres import FakePostgresPool

from app.engine.git.clone import CloneError
from app.engine.graph.nodes import count_repo_nodes
from app.engine.pipeline import run_ingest_pipeline
from app.engine.store.postgres import create_ingest_job, get_job, get_repo

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "resolve"


def _create_job(pool: FakePostgresPool, *names: str) -> tuple[UUID, dict[str, UUID]]:
    job_id = asyncio.run(
        create_ingest_job(
            pool,
            [{"git_url": f"https://github.com/org/{name}.git", "name": name} for name in names],
        )
    )
    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    return job_id, {repo["name"]: repo["repo_id"] for repo in job["repos"]}


def _run(pool: FakePostgresPool, job_id: UUID, tmp_path: Path, driver: FakeNeo4jDriver) -> None:
    asyncio.run(
        run_ingest_pipeline(
            pool,
            job_id,
            workspace_dir=str(tmp_path / "workspaces"),
            timeout_seconds=30,
            max_bytes=10_000_000,
            keep_workspace=False,
            max_file_bytes=1_000_000,
            max_chunk_chars=800,
            driver=driver,
            database="neo4j",
            embedding_model="fake",
            embedding_dimensions=384,
            embedder=FakeEmbedder(),
        )
    )


def _job(pool: FakePostgresPool, job_id: UUID) -> dict:
    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    return job


def test_pipeline_marks_job_ready_when_both_repos_succeed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend", "frontend")
    driver = FakeNeo4jDriver()

    def _clone(_git_url: str, dest: Path, *_args: object, **_kwargs: object) -> str:
        shutil.copytree(FIXTURE, dest, dirs_exist_ok=True)
        return "abc123"

    monkeypatch.setattr("app.engine.git.stage.clone_repo", _clone)
    _run(pool, job_id, tmp_path, driver)

    job = _job(pool, job_id)
    assert job["status"] == "ready"
    assert job["error"] is None
    for repo in job["repos"]:
        catalog = asyncio.run(get_repo(pool, repo["repo_id"]))
        assert catalog is not None
        assert catalog["status"] == "ready"
        assert repo["stage"] == "ready"
        assert repo["counts"]["kept"] == 2
        assert repo["counts"]["nodes_written"] >= 1
        assert repo["counts"]["embeddings_written"] >= 1
    assert {node["repo_id"] for node in driver.nodes} == {str(ids["backend"]), str(ids["frontend"])}


def test_pipeline_marks_job_partial_when_one_repo_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend", "frontend")
    driver = FakeNeo4jDriver()

    def _clone(git_url: str, dest: Path, *_args: object, **_kwargs: object) -> str:
        if git_url.endswith("frontend.git"):
            raise CloneError("git command failed with exit code 1")
        shutil.copytree(FIXTURE, dest, dirs_exist_ok=True)
        return "abc123"

    monkeypatch.setattr("app.engine.git.stage.clone_repo", _clone)
    _run(pool, job_id, tmp_path, driver)

    job = _job(pool, job_id)
    rows = {repo["name"]: repo for repo in job["repos"]}
    assert job["status"] == "partial"
    assert rows["backend"]["stage"] == "ready"
    assert rows["backend"]["counts"]["nodes_written"] >= 1
    assert rows["frontend"]["stage"] == "failed"
    assert rows["frontend"]["job_repo_error"]
    frontend = asyncio.run(get_repo(pool, ids["frontend"]))
    assert frontend is not None
    assert frontend["status"] == "failed"


def test_pipeline_marks_job_failed_when_all_repos_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = FakePostgresPool()
    job_id, _ = _create_job(pool, "backend", "frontend")
    driver = FakeNeo4jDriver()

    def _clone(_git_url: str, dest: Path, *_args: object, **_kwargs: object) -> str:
        dest.mkdir(parents=True, exist_ok=True)
        raise CloneError("git command failed with exit code 1")

    monkeypatch.setattr("app.engine.git.stage.clone_repo", _clone)
    _run(pool, job_id, tmp_path, driver)

    job = _job(pool, job_id)
    assert job["status"] == "failed"
    assert all(repo["stage"] == "failed" for repo in job["repos"])
    assert driver.nodes == []


def test_pipeline_crash_marks_job_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend")
    driver = FakeNeo4jDriver()

    async def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("app.engine.pipeline.run_clone_stage", _boom)
    _run(pool, job_id, tmp_path, driver)

    job = _job(pool, job_id)
    repo = asyncio.run(get_repo(pool, ids["backend"]))
    assert job["status"] == "failed"
    assert job["repos"][0]["stage"] == "failed"
    assert job["repos"][0]["job_repo_error"] == "Ingest failed"
    assert repo is not None
    assert repo["status"] == "failed"


def test_pipeline_reingest_replaces_graph_and_updates_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend")
    driver = FakeNeo4jDriver()
    sha = {"value": "abc123"}

    def _clone(_git_url: str, dest: Path, *_args: object, **_kwargs: object) -> str:
        shutil.copytree(FIXTURE, dest, dirs_exist_ok=True)
        return sha["value"]

    monkeypatch.setattr("app.engine.git.stage.clone_repo", _clone)
    _run(pool, job_id, tmp_path, driver)

    repo_id = ids["backend"]
    first = asyncio.run(get_repo(pool, repo_id))
    first_count = asyncio.run(count_repo_nodes(driver, "neo4j", str(repo_id)))
    assert first is not None
    assert first["status"] == "ready"
    assert first["commit_sha"] == "abc123"
    assert first["last_ingested_at"] is not None
    assert first_count >= 1

    sha["value"] = "def456"
    second_job, second_ids = _create_job(pool, "backend")
    assert second_ids["backend"] == repo_id
    _run(pool, second_job, tmp_path, driver)

    second = asyncio.run(get_repo(pool, repo_id))
    second_count = asyncio.run(count_repo_nodes(driver, "neo4j", str(repo_id)))
    assert second is not None
    assert second["status"] == "ready"
    assert second["commit_sha"] == "def456"
    assert second["last_ingested_at"] is not None
    assert second_count == first_count
    assert {node["repo_id"] for node in driver.nodes} == {str(repo_id)}
