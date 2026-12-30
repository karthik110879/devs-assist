import asyncio
import logging
from typing import Any
from uuid import UUID

from asyncpg import Pool

from app.engine.parse.model import ParseResult
from app.engine.resolve.model import ResolveResult
from app.engine.resolve.resolver import resolve_repo
from app.engine.store.postgres import get_job, update_job_repo_stage, update_repo_status

logger = logging.getLogger(__name__)


async def run_resolve_stage(
    pool: Pool | None,
    job_id: UUID,
    parsed: dict[UUID, ParseResult],
) -> dict[UUID, ResolveResult]:
    job = await get_job(pool, job_id)
    if job is None:
        logger.warning("Resolve stage skipped; job %s was not found", job_id)
        return {}

    resolved: dict[UUID, ResolveResult] = {}
    for repo in job["repos"]:
        parse_result = parsed.get(repo["repo_id"])
        if parse_result is None:
            continue
        result = await _resolve_one_repo(pool, job_id, repo, parse_result)
        if result is not None:
            resolved[repo["repo_id"]] = result
    return resolved


async def _resolve_one_repo(
    pool: Pool | None,
    job_id: UUID,
    repo: dict[str, Any],
    parse_result: ParseResult,
) -> ResolveResult | None:
    repo_id = repo["repo_id"]
    if repo.get("stage") == "failed" or repo.get("status") == "failed":
        return None

    logger.info("Resolving job_id=%s repo_id=%s", job_id, repo_id)
    await update_job_repo_stage(pool, job_id, repo_id, "resolving")
    await update_repo_status(pool, repo_id, "resolving")

    try:
        result = await asyncio.to_thread(resolve_repo, parse_result)
    except Exception:
        logger.exception("Resolve failed for job_id=%s repo_id=%s", job_id, repo_id)
        await update_job_repo_stage(pool, job_id, repo_id, "failed", error="Resolve failed")
        await update_repo_status(pool, repo_id, "failed", error="Resolve failed")
        return None

    counts = dict(repo.get("counts") or {})
    counts.update(result.counts)
    await update_job_repo_stage(pool, job_id, repo_id, "resolving", counts=counts)
    logger.info("Resolved job_id=%s repo_id=%s", job_id, repo_id)
    return result
