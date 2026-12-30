import asyncio
import logging
from pathlib import Path
from typing import Any
from uuid import UUID

from asyncpg import Pool

from app.engine.git.clone import CloneError, clone_repo, remove_workspace, workspace_path
from app.engine.git.urls import UnsafeGitUrl, validate_git_url
from app.engine.store.postgres import get_job, update_job_repo_stage, update_repo_status

logger = logging.getLogger(__name__)


async def run_clone_stage(
    pool: Pool | None,
    job_id: UUID,
    *,
    workspace_dir: str,
    timeout_seconds: float,
    max_bytes: int,
    keep_workspace: bool,
) -> None:
    job = await get_job(pool, job_id)
    if job is None:
        logger.warning("Clone stage skipped; job %s was not found", job_id)
        return

    for repo in job["repos"]:
        await _clone_one_repo(
            pool,
            job_id,
            repo,
            workspace_dir=workspace_dir,
            timeout_seconds=timeout_seconds,
            max_bytes=max_bytes,
            keep_workspace=keep_workspace,
        )


async def _clone_one_repo(
    pool: Pool | None,
    job_id: UUID,
    repo: dict[str, Any],
    *,
    workspace_dir: str,
    timeout_seconds: float,
    max_bytes: int,
    keep_workspace: bool,
) -> None:
    repo_id = repo["repo_id"]
    dest = workspace_path(workspace_dir, job_id, repo_id)
    logger.info("Cloning job_id=%s repo_id=%s", job_id, repo_id)
    await update_job_repo_stage(pool, job_id, repo_id, "cloning")
    await update_repo_status(pool, repo_id, "cloning")

    try:
        git_url = validate_git_url(str(repo["git_url"]))
        branch = str(repo.get("branch") or "").strip() or None
        sha = await asyncio.to_thread(
            clone_repo,
            git_url,
            dest,
            branch,
            timeout_seconds,
            max_bytes,
        )
    except (UnsafeGitUrl, CloneError) as exc:
        await _mark_clone_failed(pool, job_id, repo_id, dest, str(exc), keep_workspace)
        return
    except Exception:
        logger.exception("Clone failed for job_id=%s repo_id=%s", job_id, repo_id)
        await _mark_clone_failed(pool, job_id, repo_id, dest, "Clone failed", keep_workspace)
        return

    await update_repo_status(pool, repo_id, "cloning", commit_sha=sha)
    await update_job_repo_stage(pool, job_id, repo_id, "cloning")
    logger.info("Cloned job_id=%s repo_id=%s", job_id, repo_id)


async def _mark_clone_failed(
    pool: Pool | None,
    job_id: UUID,
    repo_id: UUID,
    dest: Path,
    error: str,
    keep_workspace: bool,
) -> None:
    await update_job_repo_stage(pool, job_id, repo_id, "failed", error=error)
    await update_repo_status(pool, repo_id, "failed", error=error)
    if not keep_workspace:
        await asyncio.to_thread(remove_workspace, dest)
    logger.warning("Clone failed for job_id=%s repo_id=%s", job_id, repo_id)
