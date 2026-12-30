from uuid import UUID

from asyncpg import Pool
from neo4j import AsyncDriver

from app.engine.chunk.stage import run_chunk_stage
from app.engine.filter.stage import run_filter_stage
from app.engine.git.stage import run_clone_stage
from app.engine.graph.stage import run_graph_stage
from app.engine.parse.stage import run_parse_stage
from app.engine.resolve.stage import run_resolve_stage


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
    driver: AsyncDriver | None,
    database: str,
) -> None:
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
    await run_graph_stage(
        pool,
        job_id,
        parsed,
        resolved,
        chunked,
        driver=driver,
        database=database,
    )
