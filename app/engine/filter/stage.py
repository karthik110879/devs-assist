import asyncio
import logging
from typing import Any
from uuid import UUID

from asyncpg import Pool

from app.engine.filter.walk import FilterError, walk_repo
from app.engine.git.clone import workspace_path
from app.engine.store.postgres import (
    delete_repo_files,
    get_job,
    update_job_repo_stage,
    update_repo_status,
    upsert_repo_file,
)

logger = logging.getLogger(__name__)


async def run_filter_stage(
    pool: Pool | None,
    job_id: UUID,
    *,
    workspace_dir: str,
    max_file_bytes: int,
) -> None:
    job = await get_job(pool, job_id)
    if job is None:
        logger.warning("Filter stage skipped; job %s was not found", job_id)
        return

    for repo in job["repos"]:
        await _filter_one_repo(
            pool,
            job_id,
            repo,
            workspace_dir=workspace_dir,
            max_file_bytes=max_file_bytes,
        )


async def _filter_one_repo(
    pool: Pool | None,
    job_id: UUID,
    repo: dict[str, Any],
    *,
    workspace_dir: str,
    max_file_bytes: int,
) -> None:
    repo_id = repo["repo_id"]
    if repo.get("stage") == "failed" or repo.get("status") == "failed":
        return

    dest = workspace_path(workspace_dir, job_id, repo_id)
    logger.info("Filtering job_id=%s repo_id=%s", job_id, repo_id)
    await update_job_repo_stage(pool, job_id, repo_id, "filtering")
    await update_repo_status(pool, repo_id, "filtering")

    try:
        result = await asyncio.to_thread(walk_repo, dest, max_file_bytes)
        await delete_repo_files(pool, repo_id)
        for record in result.files:
            await upsert_repo_file(
                pool,
                repo_id,
                record.path,
                language=record.language,
                content_hash=record.content_hash,
                skipped=record.skipped,
                skip_reason=record.skip_reason,
            )
    except FilterError as exc:
        await _mark_filter_failed(pool, job_id, repo_id, str(exc))
        return
    except Exception:
        logger.exception("Filter failed for job_id=%s repo_id=%s", job_id, repo_id)
        await _mark_filter_failed(pool, job_id, repo_id, "Filter failed")
        return

    await update_job_repo_stage(pool, job_id, repo_id, "filtering", counts=result.counts)
    await update_repo_status(pool, repo_id, "filtering")
    logger.info("Filtered job_id=%s repo_id=%s", job_id, repo_id)


async def _mark_filter_failed(
    pool: Pool | None,
    job_id: UUID,
    repo_id: UUID,
    error: str,
) -> None:
    await update_job_repo_stage(pool, job_id, repo_id, "failed", error=error)
    await update_repo_status(pool, repo_id, "failed", error=error)
    logger.warning("Filter failed for job_id=%s repo_id=%s", job_id, repo_id)
