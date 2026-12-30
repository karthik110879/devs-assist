import asyncio
from typing import Any
from uuid import UUID

from asyncpg import Pool
from neo4j import AsyncDriver

from app.engine.git.clone import remove_repo_workspaces
from app.engine.git.urls import validate_git_url
from app.engine.graph.errors import GraphDeleteError
from app.engine.graph.nodes import delete_repo_graph
from app.engine.store.errors import RepoBusy
from app.engine.store.postgres import (
    create_ingest_job,
    delete_repo,
    get_job,
    get_repo,
    list_repos,
    repo_is_busy,
)
from app.modules.ingest.schemas import (
    IngestAccepted,
    IngestRequest,
    JobStatusResponse,
    RepoListResponse,
    RepoResponse,
)


def _repo_payload(request: IngestRequest) -> list[dict[str, Any]]:
    repos: list[dict[str, Any]] = []
    for repo in request.repos:
        item: dict[str, Any] = {"git_url": validate_git_url(repo.git_url)}
        if repo.branch is not None:
            item["branch"] = repo.branch
        if repo.name is not None:
            item["name"] = repo.name
        repos.append(item)
    return repos


async def start_ingest(pool: Pool | None, request: IngestRequest) -> IngestAccepted:
    job_id = await create_ingest_job(pool, _repo_payload(request))
    return IngestAccepted(job_id=job_id, status="queued")


async def read_job(pool: Pool | None, job_id: UUID) -> JobStatusResponse | None:
    job = await get_job(pool, job_id)
    if job is None:
        return None
    return JobStatusResponse.model_validate(job)


async def read_repos(pool: Pool | None) -> RepoListResponse:
    rows = await list_repos(pool)
    return RepoListResponse(repos=[RepoResponse.model_validate(row) for row in rows])


async def read_repo(pool: Pool | None, repo_id: UUID) -> RepoResponse | None:
    row = await get_repo(pool, repo_id)
    if row is None:
        return None
    return RepoResponse.model_validate(row)


async def remove_repo_everywhere(
    pool: Pool | None,
    repo_id: UUID,
    *,
    driver: AsyncDriver | None,
    database: str,
    workspace_dir: str,
) -> bool:
    repo = await get_repo(pool, repo_id)
    if repo is None:
        return False
    if repo_is_busy(str(repo["status"])):
        raise RepoBusy("Repository cannot be deleted while ingest is running")
    if driver is not None:
        try:
            await delete_repo_graph(driver, database, str(repo_id))
        except Exception as exc:
            raise GraphDeleteError("Neo4j graph delete failed") from exc
    deleted = await delete_repo(pool, repo_id)
    if deleted:
        await asyncio.to_thread(remove_repo_workspaces, workspace_dir, repo_id)
    return deleted
