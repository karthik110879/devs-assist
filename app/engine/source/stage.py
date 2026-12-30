import asyncio
import logging
from typing import Any
from uuid import UUID

from asyncpg import Pool

from app.engine.git.clone import workspace_path
from app.engine.parse.model import ParseResult
from app.engine.source.collect import collect_sources
from app.engine.store.postgres import (
    get_job,
    list_repo_files,
    update_job_repo_stage,
    update_repo_status,
)
from app.engine.store.sources import replace_repo_sources

logger = logging.getLogger(__name__)


async def run_source_stage(
    pool: Pool | None,
    job_id: UUID,
    parsed: dict[UUID, ParseResult],
    *,
    workspace_dir: str,
    max_file_bytes: int,
    max_total_bytes: int,
) -> None:
    job = await get_job(pool, job_id)
    if job is None:
        logger.warning("Source stage skipped; job %s was not found", job_id)
        return

    for repo in job["repos"]:
        parse_result = parsed.get(repo["repo_id"])
        if parse_result is None:
            continue
        await _store_one_repo(
            pool,
            job_id,
            repo,
            parse_result,
            workspace_dir=workspace_dir,
            max_file_bytes=max_file_bytes,
            max_total_bytes=max_total_bytes,
        )


async def _store_one_repo(
    pool: Pool | None,
    job_id: UUID,
    repo: dict[str, Any],
    parse_result: ParseResult,
    *,
    workspace_dir: str,
    max_file_bytes: int,
    max_total_bytes: int,
) -> None:
    repo_id = repo["repo_id"]
    if repo.get("stage") == "failed" or repo.get("status") == "failed":
        return

    logger.info("Storing sources job_id=%s repo_id=%s", job_id, repo_id)
    try:
        snapshot = await asyncio.to_thread(
            collect_sources,
            workspace_path(workspace_dir, job_id, repo_id),
            parse_result,
            await list_repo_files(pool, repo_id),
            max_file_bytes=max_file_bytes,
            max_total_bytes=max_total_bytes,
        )
        await replace_repo_sources(pool, repo_id, snapshot.files)
    except Exception as exc:
        # Postgres error details can include row content, so log only the exception type.
        logger.error(
            "Source write failed for job_id=%s repo_id=%s error=%s",
            job_id,
            repo_id,
            type(exc).__name__,
        )
        await update_job_repo_stage(
            pool, job_id, repo_id, "failed", error="Source write failed"
        )
        await update_repo_status(pool, repo_id, "failed", error="Source write failed")
        return

    counts = dict(repo.get("counts") or {})
    counts.update(snapshot.counts)
    await update_job_repo_stage(pool, job_id, repo_id, repo["stage"], counts=counts)
    logger.info("Stored sources job_id=%s repo_id=%s", job_id, repo_id)
