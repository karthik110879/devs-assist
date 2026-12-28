import asyncio
import shutil
from pathlib import Path
from uuid import UUID

from fake_postgres import FakePostgresPool

from app.engine.git.clone import workspace_path
from app.engine.parse.stage import run_parse_stage
from app.engine.store.postgres import (
    create_ingest_job,
    get_job,
    get_repo,
    list_repo_files,
    update_job_repo_stage,
    update_repo_status,
    upsert_repo_file,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "parse"


def _prepare_filtered_repo(
    pool: FakePostgresPool,
    tmp_path: Path,
    git_url: str,
    files: dict[str, str],
) -> tuple[UUID, UUID, Path]:
    job_id = asyncio.run(create_ingest_job(pool, [{"git_url": git_url}]))
    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    repo_id = job["repos"][0]["repo_id"]
    asyncio.run(
        update_job_repo_stage(
            pool,
            job_id,
            repo_id,
            "filtering",
            counts={"kept": len(files)},
        )
    )
    asyncio.run(update_repo_status(pool, repo_id, "filtering"))
    dest = workspace_path(tmp_path / "workspaces", job_id, repo_id)
    dest.mkdir(parents=True, exist_ok=True)
    for name, language in files.items():
        source = FIXTURE / name
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, target)
        asyncio.run(
            upsert_repo_file(
                pool,
                repo_id,
                name,
                language=language,
                content_hash="abc",
                skipped=False,
            )
        )
    return job_id, repo_id, dest


def test_parse_stage_stores_counts_and_parsing_status(tmp_path: Path) -> None:
    pool = FakePostgresPool()
    job_id, repo_id, dest = _prepare_filtered_repo(
        pool,
        tmp_path,
        "https://github.com/org/backend.git",
        {"sample.py": "python", "sample.ts": "typescript"},
    )

    parsed = asyncio.run(
        run_parse_stage(pool, job_id, workspace_dir=str(tmp_path / "workspaces"))
    )

    job = asyncio.run(get_job(pool, job_id))
    repo = asyncio.run(get_repo(pool, repo_id))
    assert job is not None
    assert repo is not None
    assert repo["status"] == "parsing"
    assert job["repos"][0]["stage"] == "parsing"
    assert job["repos"][0]["counts"]["kept"] == 2
    assert job["repos"][0]["counts"]["parsed"] == 2
    assert job["repos"][0]["counts"]["symbols"] >= 2
    assert repo_id in parsed
    assert dest.exists()


def test_parse_stage_marks_unreadable_and_fails_when_none_parse(tmp_path: Path) -> None:
    pool = FakePostgresPool()
    job_id = asyncio.run(
        create_ingest_job(pool, [{"git_url": "https://github.com/org/backend.git"}])
    )
    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    repo_id = job["repos"][0]["repo_id"]
    asyncio.run(update_job_repo_stage(pool, job_id, repo_id, "filtering"))
    asyncio.run(update_repo_status(pool, repo_id, "filtering"))
    dest = workspace_path(tmp_path / "workspaces", job_id, repo_id)
    dest.mkdir(parents=True, exist_ok=True)
    asyncio.run(
        upsert_repo_file(
            pool,
            repo_id,
            "missing.py",
            language="python",
            skipped=False,
        )
    )

    asyncio.run(run_parse_stage(pool, job_id, workspace_dir=str(tmp_path / "workspaces")))

    repo = asyncio.run(get_repo(pool, repo_id))
    files = asyncio.run(list_repo_files(pool, repo_id))
    updated = asyncio.run(get_job(pool, job_id))
    assert repo is not None
    assert repo["status"] == "failed"
    assert updated is not None
    assert updated["repos"][0]["stage"] == "failed"
    assert files[0]["skipped"] is True
    assert files[0]["skip_reason"] == "unreadable"


def test_parse_stage_missing_workspace_fails(tmp_path: Path) -> None:
    pool = FakePostgresPool()
    job_id, repo_id, dest = _prepare_filtered_repo(
        pool,
        tmp_path,
        "https://github.com/org/backend.git",
        {"sample.py": "python"},
    )
    shutil.rmtree(dest)

    asyncio.run(run_parse_stage(pool, job_id, workspace_dir=str(tmp_path / "workspaces")))

    repo = asyncio.run(get_repo(pool, repo_id))
    updated = asyncio.run(get_job(pool, job_id))
    assert repo is not None
    assert repo["status"] == "failed"
    assert updated is not None
    assert updated["repos"][0]["stage"] == "failed"


def test_parse_stage_isolates_repo_failures(tmp_path: Path) -> None:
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
        asyncio.run(update_job_repo_stage(pool, job_id, repo["repo_id"], "filtering"))
        asyncio.run(update_repo_status(pool, repo["repo_id"], "filtering"))

    backend_id = by_name["backend"]["repo_id"]
    dest = workspace_path(tmp_path / "workspaces", job_id, backend_id)
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE / "sample.py", dest / "sample.py")
    asyncio.run(
        upsert_repo_file(pool, backend_id, "sample.py", language="python", skipped=False)
    )

    asyncio.run(run_parse_stage(pool, job_id, workspace_dir=str(tmp_path / "workspaces")))

    updated = asyncio.run(get_job(pool, job_id))
    assert updated is not None
    stages = {repo["name"]: repo["stage"] for repo in updated["repos"]}
    assert stages["backend"] == "parsing"
    assert stages["frontend"] == "failed"
