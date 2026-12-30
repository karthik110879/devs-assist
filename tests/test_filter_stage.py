import asyncio
import shutil
from pathlib import Path
from uuid import UUID

from fake_postgres import FakePostgresPool

from app.engine.filter.stage import run_filter_stage
from app.engine.git.clone import workspace_path
from app.engine.store.postgres import (
    create_ingest_job,
    get_job,
    get_repo,
    list_repo_files,
    update_job_repo_stage,
    update_repo_status,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "filter_repo"


def _prepare_cloned_repo(
    pool: FakePostgresPool, tmp_path: Path, git_url: str
) -> tuple[UUID, UUID, Path]:
    job_id = asyncio.run(create_ingest_job(pool, [{"git_url": git_url}]))
    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    repo_id = job["repos"][0]["repo_id"]
    asyncio.run(update_job_repo_stage(pool, job_id, repo_id, "cloning"))
    asyncio.run(update_repo_status(pool, repo_id, "cloning"))
    dest = workspace_path(tmp_path / "workspaces", job_id, repo_id)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(FIXTURE, dest)
    git_dir = dest / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("[core]\n", encoding="utf-8")
    return job_id, repo_id, dest


def test_filter_stage_stores_counts_and_file_rows(tmp_path: Path) -> None:
    pool = FakePostgresPool()
    job_id, repo_id, dest = _prepare_cloned_repo(
        pool, tmp_path, "https://github.com/org/backend.git"
    )

    asyncio.run(
        run_filter_stage(
            pool,
            job_id,
            workspace_dir=str(tmp_path / "workspaces"),
            max_file_bytes=1_048_576,
        )
    )

    job = asyncio.run(get_job(pool, job_id))
    repo = asyncio.run(get_repo(pool, repo_id))
    files = {row["path"]: row for row in asyncio.run(list_repo_files(pool, repo_id))}

    assert job is not None
    assert repo is not None
    assert repo["status"] == "filtering"
    assert job["repos"][0]["stage"] == "filtering"
    assert job["repos"][0]["counts"]["kept"] >= 1
    assert job["repos"][0]["counts"]["skipped"] >= 1
    assert job["repos"][0]["counts"]["seen"] == (
        job["repos"][0]["counts"]["kept"] + job["repos"][0]["counts"]["skipped"]
    )
    assert files["app/models/user.rb"]["skipped"] is False
    assert files["app/models/user.rb"]["content_hash"]
    assert files["app/models/user.rb"]["language"] == "ruby"
    assert files["static/app.min.js"]["skip_reason"] == "minified"
    assert dest.exists()


def test_filter_stage_marks_missing_workspace_failed(tmp_path: Path) -> None:
    pool = FakePostgresPool()
    job_id = asyncio.run(
        create_ingest_job(pool, [{"git_url": "https://github.com/org/backend.git"}])
    )
    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    repo_id = job["repos"][0]["repo_id"]
    asyncio.run(update_job_repo_stage(pool, job_id, repo_id, "cloning"))
    asyncio.run(update_repo_status(pool, repo_id, "cloning"))

    asyncio.run(
        run_filter_stage(
            pool,
            job_id,
            workspace_dir=str(tmp_path / "workspaces"),
            max_file_bytes=1_048_576,
        )
    )

    repo = asyncio.run(get_repo(pool, repo_id))
    updated = asyncio.run(get_job(pool, job_id))
    assert repo is not None
    assert repo["status"] == "failed"
    assert updated is not None
    assert updated["repos"][0]["stage"] == "failed"


def test_filter_stage_isolates_repo_failures(tmp_path: Path) -> None:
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
    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    by_name = {repo["name"]: repo for repo in job["repos"]}

    for repo in job["repos"]:
        asyncio.run(update_job_repo_stage(pool, job_id, repo["repo_id"], "cloning"))
        asyncio.run(update_repo_status(pool, repo["repo_id"], "cloning"))

    backend_dest = workspace_path(
        tmp_path / "workspaces", job_id, by_name["backend"]["repo_id"]
    )
    backend_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(FIXTURE, backend_dest)
    git_dir = backend_dest / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("[core]\n", encoding="utf-8")

    asyncio.run(
        run_filter_stage(
            pool,
            job_id,
            workspace_dir=str(tmp_path / "workspaces"),
            max_file_bytes=1_048_576,
        )
    )

    updated = asyncio.run(get_job(pool, job_id))
    assert updated is not None
    stages = {repo["name"]: repo["stage"] for repo in updated["repos"]}
    assert stages["backend"] == "filtering"
    assert stages["frontend"] == "failed"
