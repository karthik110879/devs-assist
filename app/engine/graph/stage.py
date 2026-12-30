import logging
from typing import Any
from uuid import UUID

from asyncpg import Pool
from neo4j import AsyncDriver

from app.engine.chunk.model import ChunkResult
from app.engine.graph.errors import Neo4jUnavailable
from app.engine.graph.writer import write_repo_graph
from app.engine.parse.model import ParseResult
from app.engine.resolve.model import ResolveResult
from app.engine.store.postgres import (
    get_job,
    get_repo,
    update_job_repo_stage,
    update_repo_status,
)

logger = logging.getLogger(__name__)


async def run_graph_stage(
    pool: Pool | None,
    job_id: UUID,
    parsed: dict[UUID, ParseResult],
    resolved: dict[UUID, ResolveResult],
    chunked: dict[UUID, ChunkResult],
    *,
    driver: AsyncDriver | None,
    database: str,
) -> None:
    job = await get_job(pool, job_id)
    if job is None:
        logger.warning("Graph stage skipped; job %s was not found", job_id)
        return

    for repo in job["repos"]:
        repo_id = repo["repo_id"]
        if repo_id not in resolved or repo_id not in chunked:
            continue
        await _write_one_repo(
            pool,
            job_id,
            repo,
            parsed.get(repo_id),
            resolved[repo_id],
            chunked[repo_id],
            driver=driver,
            database=database,
        )


async def _write_one_repo(
    pool: Pool | None,
    job_id: UUID,
    repo: dict[str, Any],
    parse_result: ParseResult | None,
    resolved: ResolveResult,
    chunked: ChunkResult,
    *,
    driver: AsyncDriver | None,
    database: str,
) -> None:
    repo_id = repo["repo_id"]
    if repo.get("stage") == "failed" or repo.get("status") == "failed":
        return

    logger.info("Writing graph job_id=%s repo_id=%s", job_id, repo_id)
    await update_job_repo_stage(pool, job_id, repo_id, "writing_graph")
    await update_repo_status(pool, repo_id, "writing_graph")

    try:
        stored = await get_repo(pool, repo_id)
        if stored is None:
            raise RuntimeError("Repository row is missing")
        languages = _languages(parse_result)
        counts = await write_repo_graph(
            driver, database, stored, resolved, chunked, languages
        )
    except Neo4jUnavailable:
        await _mark_failed(pool, job_id, repo_id, "Neo4j is not configured")
        return
    except Exception:
        logger.exception("Graph write failed for job_id=%s repo_id=%s", job_id, repo_id)
        await _mark_failed(pool, job_id, repo_id, "Graph write failed")
        return

    merged = dict(repo.get("counts") or {})
    merged.update(counts)
    await update_job_repo_stage(pool, job_id, repo_id, "writing_graph", counts=merged)
    logger.info("Wrote graph job_id=%s repo_id=%s", job_id, repo_id)


def _languages(parse_result: ParseResult | None) -> dict[str, str | None]:
    if parse_result is None:
        return {}
    return {item.path: item.language for item in parse_result.files if not item.skipped}


async def _mark_failed(
    pool: Pool | None,
    job_id: UUID,
    repo_id: UUID,
    error: str,
) -> None:
    await update_job_repo_stage(pool, job_id, repo_id, "failed", error=error)
    await update_repo_status(pool, repo_id, "failed", error=error)
    logger.warning("Graph write failed for job_id=%s repo_id=%s", job_id, repo_id)
