import asyncio
import logging
from typing import Any
from uuid import UUID

from asyncpg import Pool

from app.engine.git.clone import workspace_path
from app.engine.parse.model import ParseResult
from app.engine.parse.parser import ParseError, parse_kept_files
from app.engine.store.postgres import (
    get_job,
    list_repo_files,
    update_job_repo_stage,
    update_repo_status,
    upsert_repo_file,
)

logger = logging.getLogger(__name__)


async def run_parse_stage(
    pool: Pool | None,
    job_id: UUID,
    *,
    workspace_dir: str,
) -> dict[UUID, ParseResult]:
    job = await get_job(pool, job_id)
    if job is None:
        logger.warning("Parse stage skipped; job %s was not found", job_id)
        return {}

    parsed: dict[UUID, ParseResult] = {}
    for repo in job["repos"]:
        result = await _parse_one_repo(
            pool,
            job_id,
            repo,
            workspace_dir=workspace_dir,
        )
        if result is not None:
            parsed[repo["repo_id"]] = result
    return parsed


async def _parse_one_repo(
    pool: Pool | None,
    job_id: UUID,
    repo: dict[str, Any],
    *,
    workspace_dir: str,
) -> ParseResult | None:
    repo_id = repo["repo_id"]
    if repo.get("stage") == "failed" or repo.get("status") == "failed":
        return None

    dest = workspace_path(workspace_dir, job_id, repo_id)
    logger.info("Parsing job_id=%s repo_id=%s", job_id, repo_id)
    await update_job_repo_stage(pool, job_id, repo_id, "parsing")
    await update_repo_status(pool, repo_id, "parsing")

    try:
        kept_files = await list_repo_files(pool, repo_id)
        result = await asyncio.to_thread(parse_kept_files, str(repo_id), dest, kept_files)
        for item in result.files:
            if not item.skipped:
                continue
            existing = next((row for row in kept_files if row["path"] == item.path), None)
            await upsert_repo_file(
                pool,
                repo_id,
                item.path,
                language=item.language,
                content_hash=None if existing is None else existing.get("content_hash"),
                skipped=True,
                skip_reason=item.skip_reason,
            )
        if result.parsed == 0:
            await _mark_parse_failed(pool, job_id, repo_id, "No files parsed")
            return None
    except ParseError as exc:
        await _mark_parse_failed(pool, job_id, repo_id, str(exc))
        return None
    except Exception:
        logger.exception("Parse failed for job_id=%s repo_id=%s", job_id, repo_id)
        await _mark_parse_failed(pool, job_id, repo_id, "Parse failed")
        return None

    counts = dict(repo.get("counts") or {})
    counts.update(result.counts)
    await update_job_repo_stage(pool, job_id, repo_id, "parsing", counts=counts)
    await update_repo_status(pool, repo_id, "parsing")
    logger.info("Parsed job_id=%s repo_id=%s", job_id, repo_id)
    return result


async def _mark_parse_failed(
    pool: Pool | None,
    job_id: UUID,
    repo_id: UUID,
    error: str,
) -> None:
    await update_job_repo_stage(pool, job_id, repo_id, "failed", error=error)
    await update_repo_status(pool, repo_id, "failed", error=error)
    logger.warning("Parse failed for job_id=%s repo_id=%s", job_id, repo_id)
