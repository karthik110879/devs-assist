import asyncio
import logging
from typing import Any
from uuid import UUID

from asyncpg import Pool

from app.engine.chunk.chunker import chunk_repo
from app.engine.chunk.model import ChunkResult
from app.engine.parse.model import ParseResult
from app.engine.store.postgres import get_job, update_job_repo_stage, update_repo_status

logger = logging.getLogger(__name__)


async def run_chunk_stage(
    pool: Pool | None,
    job_id: UUID,
    parsed: dict[UUID, ParseResult],
    *,
    max_chars: int,
) -> dict[UUID, ChunkResult]:
    job = await get_job(pool, job_id)
    if job is None:
        logger.warning("Chunk stage skipped; job %s was not found", job_id)
        return {}

    chunked: dict[UUID, ChunkResult] = {}
    for repo in job["repos"]:
        parse_result = parsed.get(repo["repo_id"])
        if parse_result is None:
            continue
        result = await _chunk_one_repo(pool, job_id, repo, parse_result, max_chars)
        if result is not None:
            chunked[repo["repo_id"]] = result
    return chunked


async def _chunk_one_repo(
    pool: Pool | None,
    job_id: UUID,
    repo: dict[str, Any],
    parse_result: ParseResult,
    max_chars: int,
) -> ChunkResult | None:
    repo_id = repo["repo_id"]
    if repo.get("stage") == "failed" or repo.get("status") == "failed":
        return None

    logger.info("Chunking job_id=%s repo_id=%s", job_id, repo_id)
    await update_job_repo_stage(pool, job_id, repo_id, "chunking")
    await update_repo_status(pool, repo_id, "chunking")

    try:
        result = await asyncio.to_thread(chunk_repo, parse_result, max_chars)
    except Exception:
        logger.exception("Chunk failed for job_id=%s repo_id=%s", job_id, repo_id)
        await update_job_repo_stage(pool, job_id, repo_id, "failed", error="Chunk failed")
        await update_repo_status(pool, repo_id, "failed", error="Chunk failed")
        return None

    counts = dict(repo.get("counts") or {})
    counts.update(result.counts)
    await update_job_repo_stage(pool, job_id, repo_id, "chunking", counts=counts)
    logger.info("Chunked job_id=%s repo_id=%s", job_id, repo_id)
    return result
