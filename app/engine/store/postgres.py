import json
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

from asyncpg import Pool, Record

from app.engine.store.errors import PostgresUnavailable, RepoBusy

REPO_STAGES = (
    "queued",
    "cloning",
    "filtering",
    "parsing",
    "resolving",
    "chunking",
    "writing_graph",
    "embedding",
    "ready",
    "failed",
)
JOB_STATUSES = ("queued", "ready", "partial", "failed")
SUCCESS_STAGES = ("ready",)
TERMINAL_STATUSES = ("ready", "failed")
BUSY_STATUSES = tuple(stage for stage in REPO_STAGES if stage not in TERMINAL_STATUSES)
INTERRUPTED_ERROR = "Ingest was interrupted by a server restart"


def require_pool(pool: Pool | None) -> Pool:
    if pool is None:
        raise PostgresUnavailable("Postgres is not configured")
    return pool


def repo_name_from_url(git_url: str) -> str:
    path = urlparse(git_url).path.rstrip("/")
    name = path.rsplit("/", 1)[-1] if path else "repo"
    if name.endswith(".git"):
        name = name[:-4]
    return name or "repo"


def _normalize_branch(branch: str | None) -> str:
    if branch is None:
        return ""
    return branch.strip()


def repo_is_busy(status: str) -> bool:
    return status in BUSY_STATUSES


def _json_value(value: object) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        return json.loads(value)
    return value


def _record_to_dict(record: Record | dict[str, Any]) -> dict[str, Any]:
    data = dict(record)
    for key in ("requested_payload", "counts"):
        if key in data:
            data[key] = _json_value(data[key])
    return data


async def create_ingest_job(pool: Pool | None, repos: list[dict[str, Any]]) -> UUID:
    pool = require_pool(pool)
    if not 1 <= len(repos) <= 2:
        raise ValueError("Ingest jobs accept 1 or 2 repositories")

    job_id = uuid4()
    payload = {"repos": repos}

    async with pool.acquire() as connection:
        async with connection.transaction():
            resolved: list[tuple[str, str, str, dict[str, Any] | None]] = []
            for repo in repos:
                git_url = str(repo["git_url"]).strip()
                branch = _normalize_branch(repo.get("branch"))
                name = str(repo.get("name") or "").strip() or repo_name_from_url(git_url)
                existing = await connection.fetchrow(
                    """
                    SELECT repo_id, status FROM repositories
                    WHERE git_url = $1 AND branch = $2
                    FOR UPDATE
                    """,
                    git_url,
                    branch,
                )
                if existing is not None and repo_is_busy(str(existing["status"])):
                    raise RepoBusy("Repository ingest is already running")
                resolved.append((git_url, branch, name, existing))
            await connection.execute(
                """
                INSERT INTO ingest_jobs (job_id, status, requested_payload)
                VALUES ($1, $2, $3::jsonb)
                """,
                job_id,
                "queued",
                json.dumps(payload),
            )
            for git_url, branch, name, existing in resolved:
                if existing is None:
                    repo_id = uuid4()
                    await connection.execute(
                        """
                        INSERT INTO repositories (repo_id, name, git_url, branch, status)
                        VALUES ($1, $2, $3, $4, $5)
                        """,
                        repo_id,
                        name,
                        git_url,
                        branch,
                        "queued",
                    )
                else:
                    repo_id = existing["repo_id"]
                    await connection.execute(
                        """
                        UPDATE repositories
                        SET name = $2, status = $3, error = NULL, updated_at = now()
                        WHERE repo_id = $1
                        """,
                        repo_id,
                        name,
                        "queued",
                    )
                await connection.execute(
                    """
                    INSERT INTO ingest_job_repos (job_id, repo_id, stage, counts)
                    VALUES ($1, $2, $3, $4::jsonb)
                    """,
                    job_id,
                    repo_id,
                    "queued",
                    "{}",
                )
    return job_id


async def get_job(pool: Pool | None, job_id: UUID) -> dict[str, Any] | None:
    pool = require_pool(pool)
    async with pool.acquire() as connection:
        job = await connection.fetchrow(
            """
            SELECT job_id, status, requested_payload, error, created_at, updated_at
            FROM ingest_jobs
            WHERE job_id = $1
            """,
            job_id,
        )
        if job is None:
            return None
        repo_rows = await connection.fetch(
            """
            SELECT r.repo_id, r.name, r.git_url, r.branch, r.commit_sha, r.status,
                   r.last_ingested_at, r.error, jr.stage, jr.counts,
                   jr.error AS job_repo_error
            FROM ingest_job_repos jr
            JOIN repositories r ON r.repo_id = jr.repo_id
            WHERE jr.job_id = $1
            ORDER BY r.git_url
            """,
            job_id,
        )
    result = _record_to_dict(job)
    result["repos"] = [_record_to_dict(row) for row in repo_rows]
    return result


async def list_repos(pool: Pool | None) -> list[dict[str, Any]]:
    pool = require_pool(pool)
    async with pool.acquire() as connection:
        rows = await connection.fetch(
            """
            SELECT repo_id, name, git_url, branch, commit_sha, status,
                   last_ingested_at, error, created_at, updated_at
            FROM repositories
            ORDER BY created_at, git_url
            """
        )
    return [_record_to_dict(row) for row in rows]


async def delete_repo(pool: Pool | None, repo_id: UUID) -> bool:
    """Delete a repo with every conversation that used it."""
    pool = require_pool(pool)
    async with pool.acquire() as connection, connection.transaction():
        # Locked first, so that no new conversation can use the repo in between.
        await connection.fetchrow(
            "SELECT repo_id FROM repositories WHERE repo_id = $1 FOR UPDATE", repo_id
        )
        await connection.execute("DELETE FROM conversations WHERE $1 = ANY(repo_ids)", repo_id)
        row = await connection.fetchrow(
            """
            DELETE FROM repositories
            WHERE repo_id = $1
            RETURNING repo_id
            """,
            repo_id,
        )
    return row is not None


async def get_repo(pool: Pool | None, repo_id: UUID) -> dict[str, Any] | None:
    pool = require_pool(pool)
    async with pool.acquire() as connection:
        row = await connection.fetchrow(
            """
            SELECT repo_id, name, git_url, branch, commit_sha, status,
                   last_ingested_at, error, created_at, updated_at
            FROM repositories
            WHERE repo_id = $1
            """,
            repo_id,
        )
    if row is None:
        return None
    return _record_to_dict(row)


async def update_job_repo_stage(
    pool: Pool | None,
    job_id: UUID,
    repo_id: UUID,
    stage: str,
    counts: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    pool = require_pool(pool)
    if stage not in REPO_STAGES:
        raise ValueError(f"Unknown ingest stage: {stage}")
    async with pool.acquire() as connection:
        await connection.execute(
            """
            UPDATE ingest_job_repos
            SET stage = $3,
                counts = COALESCE($4::jsonb, counts),
                error = $5,
                updated_at = now()
            WHERE job_id = $1 AND repo_id = $2
            """,
            job_id,
            repo_id,
            stage,
            None if counts is None else json.dumps(counts),
            error,
        )


async def finalize_ingest_job(pool: Pool | None, job_id: UUID) -> None:
    job = await get_job(pool, job_id)
    if job is None:
        return
    stages = [repo["stage"] for repo in job["repos"]]
    if any(stage not in SUCCESS_STAGES and stage != "failed" for stage in stages):
        status = "failed"
    elif stages and all(stage in SUCCESS_STAGES for stage in stages):
        status = "ready"
    elif stages and all(stage == "failed" for stage in stages):
        status = "failed"
    elif stages:
        status = "partial"
    else:
        status = "failed"
    await update_job_status(pool, job_id, status)


async def update_job_status(
    pool: Pool | None,
    job_id: UUID,
    status: str,
    error: str | None = None,
) -> None:
    pool = require_pool(pool)
    if status not in JOB_STATUSES:
        raise ValueError(f"Unknown job status: {status}")
    async with pool.acquire() as connection:
        await connection.execute(
            """
            UPDATE ingest_jobs
            SET status = $2, error = $3, updated_at = now()
            WHERE job_id = $1
            """,
            job_id,
            status,
            error,
        )


async def update_repo_status(
    pool: Pool | None,
    repo_id: UUID,
    status: str,
    commit_sha: str | None = None,
    error: str | None = None,
) -> None:
    pool = require_pool(pool)
    if status not in REPO_STAGES:
        raise ValueError(f"Unknown repo status: {status}")
    async with pool.acquire() as connection:
        await connection.execute(
            """
            UPDATE repositories
            SET status = $2,
                commit_sha = COALESCE($3, commit_sha),
                error = $4,
                last_ingested_at = CASE WHEN $2 = 'ready' THEN now() ELSE last_ingested_at END,
                updated_at = now()
            WHERE repo_id = $1
            """,
            repo_id,
            status,
            commit_sha,
            error,
        )


async def fail_interrupted_ingests(pool: Pool | None) -> int:
    """Fail ingests left unfinished by a previous process. Returns the number of repos."""
    pool = require_pool(pool)
    busy_repos = [repo for repo in await list_repos(pool) if repo_is_busy(repo["status"])]
    for repo in busy_repos:
        await update_repo_status(pool, repo["repo_id"], "failed", error=INTERRUPTED_ERROR)

    async with pool.acquire() as connection:
        open_jobs = await connection.fetch(
            """
            SELECT job_id FROM ingest_jobs
            WHERE status = $1
            ORDER BY created_at
            """,
            "queued",
        )
    for row in open_jobs:
        job_id = row["job_id"]
        job = await get_job(pool, job_id)
        if job is None:
            continue
        for repo in job["repos"]:
            if repo_is_busy(repo["stage"]):
                await update_job_repo_stage(
                    pool, job_id, repo["repo_id"], "failed", error=INTERRUPTED_ERROR
                )
        await finalize_ingest_job(pool, job_id)
    return len(busy_repos)


async def upsert_repo_file(
    pool: Pool | None,
    repo_id: UUID,
    path: str,
    language: str | None = None,
    content_hash: str | None = None,
    skipped: bool = False,
    skip_reason: str | None = None,
) -> None:
    pool = require_pool(pool)
    async with pool.acquire() as connection:
        await connection.execute(
            """
            INSERT INTO repo_files (
                repo_id, path, language, content_hash, skipped, skip_reason
            )
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (repo_id, path) DO UPDATE SET
                language = EXCLUDED.language,
                content_hash = EXCLUDED.content_hash,
                skipped = EXCLUDED.skipped,
                skip_reason = EXCLUDED.skip_reason
            """,
            repo_id,
            path,
            language,
            content_hash,
            skipped,
            skip_reason,
        )


async def delete_repo_files(pool: Pool | None, repo_id: UUID) -> None:
    pool = require_pool(pool)
    async with pool.acquire() as connection:
        await connection.execute(
            """
            DELETE FROM repo_files
            WHERE repo_id = $1
            """,
            repo_id,
        )


async def list_repo_files(pool: Pool | None, repo_id: UUID) -> list[dict[str, Any]]:
    pool = require_pool(pool)
    async with pool.acquire() as connection:
        rows = await connection.fetch(
            """
            SELECT repo_id, path, language, content_hash, skipped, skip_reason
            FROM repo_files
            WHERE repo_id = $1
            ORDER BY path
            """,
            repo_id,
        )
    return [_record_to_dict(row) for row in rows]
