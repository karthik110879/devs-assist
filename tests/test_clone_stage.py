import asyncio
from pathlib import Path

import pytest
from fake_postgres import FakePostgresPool
from git_fixtures import init_git_repo

from app.engine.git.clone import CloneError, workspace_path
from app.engine.git.stage import run_clone_stage
from app.engine.store.postgres import create_ingest_job, get_job, get_repo


def test_clone_stage_stores_sha_and_keeps_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    sha = init_git_repo(source)
    pool = FakePostgresPool()
    job_id = asyncio.run(
        create_ingest_job(pool, [{"git_url": "https://github.com/org/backend.git"}])
    )
    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    repo_id = job["repos"][0]["repo_id"]

    def _clone(
        git_url: str,
        dest: Path,
        branch: str | None,
        timeout_seconds: float,
        max_bytes: int,
    ) -> str:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "README.md").write_text("cloned\n", encoding="utf-8")
        return sha

    monkeypatch.setattr("app.engine.git.stage.clone_repo", _clone)

    asyncio.run(
        run_clone_stage(
            pool,
            job_id,
            workspace_dir=str(tmp_path / "workspaces"),
            timeout_seconds=30,
            max_bytes=10_000_000,
            keep_workspace=False,
        )
    )

    repo = asyncio.run(get_repo(pool, repo_id))
    updated = asyncio.run(get_job(pool, job_id))
    dest = workspace_path(tmp_path / "workspaces", job_id, repo_id)
    assert repo is not None
    assert repo["commit_sha"] == sha
    assert repo["status"] == "cloning"
    assert updated is not None
    assert updated["repos"][0]["stage"] == "cloning"
    assert dest.exists()


def test_clone_stage_marks_unsafe_url_failed(tmp_path: Path) -> None:
    pool = FakePostgresPool()
    job_id = asyncio.run(
        create_ingest_job(pool, [{"git_url": "file:///tmp/repo.git"}])
    )
    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    repo_id = job["repos"][0]["repo_id"]

    asyncio.run(
        run_clone_stage(
            pool,
            job_id,
            workspace_dir=str(tmp_path / "workspaces"),
            timeout_seconds=30,
            max_bytes=10_000_000,
            keep_workspace=False,
        )
    )

    repo = asyncio.run(get_repo(pool, repo_id))
    updated = asyncio.run(get_job(pool, job_id))
    dest = workspace_path(tmp_path / "workspaces", job_id, repo_id)
    assert repo is not None
    assert repo["status"] == "failed"
    assert updated is not None
    assert updated["repos"][0]["stage"] == "failed"
    assert not dest.exists()


def test_clone_stage_isolates_repo_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = FakePostgresPool()
    job_id = asyncio.run(
        create_ingest_job(
            pool,
            [
                {"git_url": "https://github.com/org/backend.git", "name": "backend"},
                {"git_url": "https://github.com/org/frontend.git", "name": "frontend"},
            ],
        )
    )

    def _clone(
        git_url: str,
        dest: Path,
        branch: str | None,
        timeout_seconds: float,
        max_bytes: int,
    ) -> str:
        if "frontend" in git_url:
            dest.mkdir(parents=True, exist_ok=True)
            raise CloneError("Clone failed")
        dest.mkdir(parents=True, exist_ok=True)
        return "abc123"

    monkeypatch.setattr("app.engine.git.stage.clone_repo", _clone)

    asyncio.run(
        run_clone_stage(
            pool,
            job_id,
            workspace_dir=str(tmp_path / "workspaces"),
            timeout_seconds=30,
            max_bytes=10_000_000,
            keep_workspace=False,
        )
    )

    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    by_name = {repo["name"]: repo for repo in job["repos"]}
    assert by_name["backend"]["stage"] == "cloning"
    assert by_name["backend"]["commit_sha"] == "abc123"
    assert by_name["frontend"]["stage"] == "failed"
    failed_dest = workspace_path(
        tmp_path / "workspaces",
        job_id,
        by_name["frontend"]["repo_id"],
    )
    kept_dest = workspace_path(
        tmp_path / "workspaces",
        job_id,
        by_name["backend"]["repo_id"],
    )
    assert kept_dest.exists()
    assert not failed_dest.exists()
