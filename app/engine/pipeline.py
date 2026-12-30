import logging
from uuid import UUID

from asyncpg import Pool
from neo4j import AsyncDriver

from app.engine.chunk.stage import run_chunk_stage
from app.engine.embed.model import Embedder
from app.engine.embed.stage import run_embed_stage
from app.engine.filter.stage import run_filter_stage
from app.engine.git.stage import run_clone_stage
from app.engine.graph.stage import run_graph_stage
from app.engine.parse.stage import run_parse_stage
from app.engine.resolve.stage import run_resolve_stage
from app.engine.source.stage import run_source_stage
from app.engine.store.postgres import (
    SUCCESS_STAGES,
    finalize_ingest_job,
    get_job,
    update_job_repo_stage,
    update_repo_status,
)

logger = logging.getLogger(__name__)


async def run_ingest_pipeline(
    pool: Pool | None,
    job_id: UUID,
    *,
    workspace_dir: str,
    timeout_seconds: float,
    max_bytes: int,
    keep_workspace: bool,
    max_file_bytes: int,
    max_chunk_chars: int,
    max_supplementary_file_bytes: int,
    max_supplementary_total_bytes: int,
    driver: AsyncDriver | None,
    database: str,
    embedding_model: str,
    embedding_dimensions: int,
    embedder: Embedder | None = None,
) -> None:
    logger.info("Ingest started job_id=%s", job_id)
    try:
        await run_clone_stage(
            pool,
            job_id,
            workspace_dir=workspace_dir,
            timeout_seconds=timeout_seconds,
            max_bytes=max_bytes,
            keep_workspace=keep_workspace,
        )
        await run_filter_stage(
            pool,
            job_id,
            workspace_dir=workspace_dir,
            max_file_bytes=max_file_bytes,
        )
        parsed = await run_parse_stage(
            pool,
            job_id,
            workspace_dir=workspace_dir,
        )
        resolved = await run_resolve_stage(pool, job_id, parsed)
        chunked = await run_chunk_stage(pool, job_id, parsed, max_chars=max_chunk_chars)
        await run_source_stage(
            pool,
            job_id,
            parsed,
            workspace_dir=workspace_dir,
            max_file_bytes=max_supplementary_file_bytes,
            max_total_bytes=max_supplementary_total_bytes,
        )
        await run_graph_stage(
            pool,
            job_id,
            parsed,
            resolved,
            chunked,
            driver=driver,
            database=database,
        )
        await run_embed_stage(
            pool,
            job_id,
            chunked,
            driver=driver,
            database=database,
            model_name=embedding_model,
            dimensions=embedding_dimensions,
            embedder=embedder,
        )
    except Exception:
        logger.exception("Ingest failed job_id=%s", job_id)
        await _fail_unfinished_repos(pool, job_id)
    await finalize_ingest_job(pool, job_id)
    logger.info("Ingest finished job_id=%s", job_id)


async def _fail_unfinished_repos(pool: Pool | None, job_id: UUID) -> None:
    job = await get_job(pool, job_id)
    if job is None:
        return
    for repo in job["repos"]:
        stage = repo["stage"]
        if stage == "failed" or stage in SUCCESS_STAGES:
            continue
        repo_id = repo["repo_id"]
        await update_job_repo_stage(pool, job_id, repo_id, "failed", error="Ingest failed")
        await update_repo_status(pool, repo_id, "failed", error="Ingest failed")
        logger.warning("Ingest failed job_id=%s repo_id=%s", job_id, repo_id)
