import asyncio

import pytest
from fake_postgres import FakePostgresPool

from app.engine.store.errors import PostgresUnavailable
from app.engine.store.postgres import (
    create_ingest_job,
    get_job,
    get_repo,
    list_repos,
    require_pool,
    update_job_repo_stage,
    update_repo_status,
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


def test_create_ingest_job_requires_pool() -> None:
    with pytest.raises(PostgresUnavailable, match="Postgres is not configured"):
        asyncio.run(
            create_ingest_job(
                None,
                [{"git_url": "https://github.com/org/backend.git"}],
            )
        )
