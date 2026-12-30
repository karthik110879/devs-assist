from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response

from app.api.deps import get_neo4j, get_postgres
from app.connectors.neo4j import Neo4jConnector
from app.connectors.postgres import PostgresConnector
from app.core.config import Settings, get_settings
from app.engine.git.urls import UnsafeGitUrl
from app.engine.graph.errors import GraphDeleteError
from app.engine.pipeline import run_ingest_pipeline
from app.engine.store.errors import PostgresUnavailable, RepoBusy
from app.modules.ingest.schemas import (
    IngestAccepted,
    IngestRequest,
    JobStatusResponse,
    RepoListResponse,
    RepoResponse,
)
from app.modules.ingest.service import (
    read_job,
    read_repo,
    read_repos,
    remove_repo_everywhere,
    start_ingest,
)

router = APIRouter(tags=["ingest"])


def _postgres_unavailable() -> HTTPException:
    return HTTPException(status_code=503, detail="Postgres is not configured")


@router.post("/ingest", response_model=IngestAccepted, status_code=202)
async def create_ingest(
    body: IngestRequest,
    background_tasks: BackgroundTasks,
    postgres: Annotated[PostgresConnector, Depends(get_postgres)],
    neo4j: Annotated[Neo4jConnector, Depends(get_neo4j)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> IngestAccepted:
    try:
        accepted = await start_ingest(postgres.pool, body)
    except UnsafeGitUrl as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RepoBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PostgresUnavailable as exc:
        raise _postgres_unavailable() from exc

    background_tasks.add_task(
        run_ingest_pipeline,
        postgres.pool,
        accepted.job_id,
        workspace_dir=settings.ingest_workspace_dir,
        timeout_seconds=settings.git_clone_timeout_seconds,
        max_bytes=settings.git_clone_max_bytes,
        keep_workspace=settings.ingest_keep_workspace,
        max_file_bytes=settings.ingest_file_max_bytes,
        max_chunk_chars=settings.ingest_chunk_max_chars,
        max_supplementary_file_bytes=settings.ingest_supplementary_file_max_bytes,
        max_supplementary_total_bytes=settings.ingest_supplementary_total_max_bytes,
        driver=neo4j.driver,
        database=neo4j.database,
        embedding_model=settings.embedding_model,
        embedding_dimensions=settings.embedding_dimensions,
    )
    return accepted


@router.get("/ingest/{job_id}", response_model=JobStatusResponse)
async def ingest_status(
    job_id: UUID,
    postgres: Annotated[PostgresConnector, Depends(get_postgres)],
) -> JobStatusResponse:
    try:
        job = await read_job(postgres.pool, job_id)
    except PostgresUnavailable as exc:
        raise _postgres_unavailable() from exc
    if job is None:
        raise HTTPException(status_code=404, detail="Ingest job not found")
    return job


@router.get("/repos", response_model=RepoListResponse)
async def catalog(
    postgres: Annotated[PostgresConnector, Depends(get_postgres)],
) -> RepoListResponse:
    try:
        return await read_repos(postgres.pool)
    except PostgresUnavailable as exc:
        raise _postgres_unavailable() from exc


@router.get("/repos/{repo_id}", response_model=RepoResponse)
async def catalog_repo(
    repo_id: UUID,
    postgres: Annotated[PostgresConnector, Depends(get_postgres)],
) -> RepoResponse:
    try:
        repo = await read_repo(postgres.pool, repo_id)
    except PostgresUnavailable as exc:
        raise _postgres_unavailable() from exc
    if repo is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    return repo


@router.delete("/repos/{repo_id}", status_code=204)
async def delete_catalog_repo(
    repo_id: UUID,
    postgres: Annotated[PostgresConnector, Depends(get_postgres)],
    neo4j: Annotated[Neo4jConnector, Depends(get_neo4j)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    try:
        deleted = await remove_repo_everywhere(
            postgres.pool,
            repo_id,
            driver=neo4j.driver,
            database=neo4j.database,
            workspace_dir=settings.ingest_workspace_dir,
        )
    except RepoBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except GraphDeleteError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except PostgresUnavailable as exc:
        raise _postgres_unavailable() from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Repository not found")
    return Response(status_code=204)
