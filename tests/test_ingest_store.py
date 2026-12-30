import asyncio
from uuid import UUID

import pytest
from fake_postgres import FakePostgresPool

from app.engine.store.errors import PostgresUnavailable, RepoBusy
from app.engine.store.postgres import (
    INTERRUPTED_ERROR,
    create_ingest_job,
    delete_repo,
    fail_interrupted_ingests,
    finalize_ingest_job,
    get_job,
    get_repo,
    list_repos,
    require_pool,
    update_job_repo_stage,
    update_repo_status,
)
from app.engine.store.sources import (
    SourceFile,
    get_repo_source,
    list_repo_sources,
    replace_repo_sources,
)


def test_require_pool_raises_when_missing() -> None:
    with pytest.raises(PostgresUnavailable, match="Postgres is not configured"):
        require_pool(None)


def test_create_job_advance_stage_and_read_back() -> None:
    pool = FakePostgresPool()
    repos = [
        {"git_url": "https://github.com/org/backend.git", "branch": "main", "name": "backend"},
        {"git_url": "https://github.com/org/frontend.git"},
    ]

    job_id = asyncio.run(create_ingest_job(pool, repos))
    job = asyncio.run(get_job(pool, job_id))
    catalog = asyncio.run(list_repos(pool))

    assert job is not None
    assert job["status"] == "queued"
    assert len(job["repos"]) == 2
    assert len(catalog) == 2
    assert {row["name"] for row in catalog} == {"backend", "frontend"}
    frontend = next(row for row in catalog if row["name"] == "frontend")
    assert frontend["branch"] == ""

    backend = next(row for row in job["repos"] if row["name"] == "backend")
    asyncio.run(update_job_repo_stage(pool, job_id, backend["repo_id"], "cloning"))
    asyncio.run(update_repo_status(pool, backend["repo_id"], "cloning"))

    updated_job = asyncio.run(get_job(pool, job_id))
    updated_repo = asyncio.run(get_repo(pool, backend["repo_id"]))

    assert updated_job is not None
    updated_backend = next(row for row in updated_job["repos"] if row["name"] == "backend")
    assert updated_backend["stage"] == "cloning"
    assert updated_repo is not None
    assert updated_repo["status"] == "cloning"


def _two_repo_job() -> tuple[FakePostgresPool, UUID, dict[str, UUID]]:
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
    return pool, job_id, {repo["name"]: repo["repo_id"] for repo in job["repos"]}


def test_finalize_ingest_job_ready_partial_and_failed() -> None:
    pool, job_id, ids = _two_repo_job()
    asyncio.run(update_job_repo_stage(pool, job_id, ids["backend"], "ready"))
    asyncio.run(update_job_repo_stage(pool, job_id, ids["frontend"], "ready"))
    asyncio.run(finalize_ingest_job(pool, job_id))
    ready = asyncio.run(get_job(pool, job_id))
    assert ready is not None
    assert ready["status"] == "ready"
    assert ready["error"] is None

    pool, job_id, ids = _two_repo_job()
    asyncio.run(update_job_repo_stage(pool, job_id, ids["backend"], "ready"))
    asyncio.run(
        update_job_repo_stage(pool, job_id, ids["frontend"], "failed", error="Clone failed")
    )
    asyncio.run(finalize_ingest_job(pool, job_id))
    partial = asyncio.run(get_job(pool, job_id))
    assert partial is not None
    assert partial["status"] == "partial"

    pool, job_id, ids = _two_repo_job()
    asyncio.run(
        update_job_repo_stage(pool, job_id, ids["backend"], "failed", error="Clone failed")
    )
    asyncio.run(
        update_job_repo_stage(pool, job_id, ids["frontend"], "failed", error="Clone failed")
    )
    asyncio.run(finalize_ingest_job(pool, job_id))
    failed = asyncio.run(get_job(pool, job_id))
    assert failed is not None
    assert failed["status"] == "failed"

    pool, job_id, ids = _two_repo_job()
    asyncio.run(update_job_repo_stage(pool, job_id, ids["backend"], "cloning"))
    asyncio.run(update_job_repo_stage(pool, job_id, ids["frontend"], "ready"))
    asyncio.run(finalize_ingest_job(pool, job_id))
    unfinished = asyncio.run(get_job(pool, job_id))
    assert unfinished is not None
    assert unfinished["status"] == "failed"

    pool, job_id, ids = _two_repo_job()
    asyncio.run(update_job_repo_stage(pool, job_id, ids["backend"], "writing_graph"))
    asyncio.run(update_job_repo_stage(pool, job_id, ids["frontend"], "writing_graph"))
    asyncio.run(finalize_ingest_job(pool, job_id))
    graph_only = asyncio.run(get_job(pool, job_id))
    assert graph_only is not None
    assert graph_only["status"] == "failed"


def test_create_ingest_job_requires_pool() -> None:
    with pytest.raises(PostgresUnavailable, match="Postgres is not configured"):
        asyncio.run(
            create_ingest_job(
                None,
                [{"git_url": "https://github.com/org/backend.git"}],
            )
        )


def test_create_ingest_job_rejects_busy_repo_and_reuses_ready_repo() -> None:
    pool = FakePostgresPool()
    repos = [{"git_url": "https://github.com/org/backend.git", "name": "backend"}]
    first_job = asyncio.run(create_ingest_job(pool, repos))
    first = asyncio.run(get_job(pool, first_job))
    assert first is not None
    repo_id = first["repos"][0]["repo_id"]

    with pytest.raises(RepoBusy, match="already running"):
        asyncio.run(create_ingest_job(pool, repos))
    assert len(asyncio.run(list_repos(pool))) == 1
    assert len(pool.ingest_jobs) == 1

    asyncio.run(update_repo_status(pool, repo_id, "ready", commit_sha="abc123"))
    second_job = asyncio.run(create_ingest_job(pool, repos))
    second = asyncio.run(get_job(pool, second_job))
    catalog = asyncio.run(get_repo(pool, repo_id))

    assert second is not None
    assert second["repos"][0]["repo_id"] == repo_id
    assert catalog is not None
    assert catalog["status"] == "queued"
    assert catalog["commit_sha"] == "abc123"

    asyncio.run(update_repo_status(pool, repo_id, "failed", error="Clone failed"))
    third_job = asyncio.run(create_ingest_job(pool, repos))
    third = asyncio.run(get_job(pool, third_job))
    assert third is not None
    assert third["repos"][0]["repo_id"] == repo_id


def test_repo_sources_replace_read_and_cascade() -> None:
    pool, _, ids = _two_repo_job()
    backend, frontend = ids["backend"], ids["frontend"]
    old = SourceFile("old.py", "code", "python", 1, "old\n")
    new = SourceFile("README.md", "doc", "markdown", 1, "new\n")
    asyncio.run(replace_repo_sources(pool, backend, [old]))
    asyncio.run(replace_repo_sources(pool, frontend, [old]))

    asyncio.run(replace_repo_sources(pool, backend, [new]))

    assert asyncio.run(get_repo_source(pool, backend, "old.py")) is None
    assert asyncio.run(get_repo_source(pool, backend, "README.md")) == {
        "repo_id": backend,
        "path": "README.md",
        "kind": "doc",
        "language": "markdown",
        "line_count": 1,
        "content": "new\n",
    }
    with pytest.raises(ValueError, match="Unknown source kind"):
        asyncio.run(
            replace_repo_sources(pool, backend, [SourceFile("a", "binary", "text", 0, "")])
        )
    assert len(asyncio.run(list_repo_sources(pool, backend))) == 1

    assert asyncio.run(delete_repo(pool, backend))
    assert asyncio.run(list_repo_sources(pool, backend)) == []
    assert len(asyncio.run(list_repo_sources(pool, frontend))) == 1


def test_fail_interrupted_ingests_frees_busy_repo_and_closes_job() -> None:
    pool, job_id, ids = _two_repo_job()
    asyncio.run(update_job_repo_stage(pool, job_id, ids["backend"], "ready"))
    asyncio.run(update_repo_status(pool, ids["backend"], "ready", commit_sha="abc123"))
    asyncio.run(
        update_job_repo_stage(
            pool, job_id, ids["frontend"], "parsing", counts={"files_kept": 3}
        )
    )
    asyncio.run(update_repo_status(pool, ids["frontend"], "parsing", commit_sha="def456"))

    assert asyncio.run(fail_interrupted_ingests(pool)) == 1

    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    assert job["status"] == "partial"
    repos = {repo["name"]: repo for repo in job["repos"]}
    assert repos["backend"]["status"] == "ready"
    assert repos["backend"]["stage"] == "ready"
    assert repos["backend"]["error"] is None
    assert repos["frontend"]["status"] == "failed"
    assert repos["frontend"]["stage"] == "failed"
    assert repos["frontend"]["error"] == INTERRUPTED_ERROR
    assert repos["frontend"]["job_repo_error"] == INTERRUPTED_ERROR
    assert repos["frontend"]["counts"] == {"files_kept": 3}
    assert repos["frontend"]["commit_sha"] == "def456"

    assert asyncio.run(fail_interrupted_ingests(pool)) == 0
    retry = asyncio.run(
        create_ingest_job(pool, [{"git_url": "https://github.com/org/frontend.git"}])
    )
    assert retry != job_id
