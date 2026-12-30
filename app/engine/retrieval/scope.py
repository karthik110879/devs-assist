"""Which repos a query may read, pinned to the ingest they were checked against."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from asyncpg import Pool
from neo4j import AsyncDriver

from app.engine.graph.nodes import get_repo_index
from app.engine.graph.schema import INDEX_VERSION
from app.engine.retrieval.errors import (
    RepoNotFound,
    RepoNotReady,
    RetrievalTimeout,
    SnapshotChanged,
    StaleIndex,
)
from app.engine.store.postgres import get_repo

MAX_REPOS = 2
INDEX_CHECK_SECONDS = 10.0


@dataclass(frozen=True)
class PinnedRepo:
    """One ingest of a repo. A re-ingest changes `last_ingested_at`, even for the same commit."""

    repo_id: UUID
    name: str
    commit_sha: str | None
    last_ingested_at: datetime | None
    git_url: str

    @property
    def graph_id(self) -> str:
        return str(self.repo_id)


def same_ingest(one: PinnedRepo, other: PinnedRepo) -> bool:
    """Whether both pins stand for the same content. A name may change without a re-ingest."""
    return (one.repo_id, one.commit_sha, one.last_ingested_at) == (
        other.repo_id,
        other.commit_sha,
        other.last_ingested_at,
    )


async def open_scope(
    pool: Pool | None,
    driver: AsyncDriver | None,
    database: str,
    repo_ids: Sequence[UUID],
    embedding_model: str,
) -> tuple[PinnedRepo, ...]:
    """Check that every repo can be queried, and pin its current ingest."""
    if not 1 <= len(repo_ids) <= MAX_REPOS or len(set(repo_ids)) != len(repo_ids):
        raise ValueError(f"A query needs 1 to {MAX_REPOS} different repositories")
    repos: list[PinnedRepo] = []
    for repo_id in repo_ids:
        row = await get_repo(pool, repo_id)
        if row is None:
            raise RepoNotFound("Repository not found")
        if row["status"] != "ready":
            raise RepoNotReady(f"Repository {row['name']} is not ready; its ingest must finish")
        await require_current_index(driver, database, str(repo_id), embedding_model)
        repos.append(
            PinnedRepo(
                repo_id, row["name"], row["commit_sha"], row["last_ingested_at"], row["git_url"]
            )
        )
    return tuple(repos)


async def verify_scope(pool: Pool | None, repos: Sequence[PinnedRepo]) -> None:
    """Raise SnapshotChanged if a repo is no longer the ingest it was pinned to.

    Re-ingest replaces the graph in place, so results read before this check may mix two ingests.
    """
    for repo in repos:
        row = await get_repo(pool, repo.repo_id)
        if (
            row is None
            or row["status"] != "ready"
            or row["commit_sha"] != repo.commit_sha
            or row["last_ingested_at"] != repo.last_ingested_at
        ):
            raise SnapshotChanged(f"Repository {repo.name} changed during the query; ask again")


async def require_current_index(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
    embedding_model: str,
) -> None:
    """Raise StaleIndex unless the repo was indexed by this version with this embedding model."""
    try:
        async with asyncio.timeout(INDEX_CHECK_SECONDS):
            index = await get_repo_index(driver, database, repo_id)
    except TimeoutError as exc:
        raise RetrievalTimeout("Checking the repository index took too long") from exc
    if index is None:
        raise StaleIndex("Repository has no index; re-ingest the repository")
    if index["index_version"] != INDEX_VERSION:
        raise StaleIndex("Repository index is out of date; re-ingest the repository")
    if index["embedding_model"] != embedding_model:
        raise StaleIndex(
            "Repository was indexed with a different embedding model; re-ingest the repository"
        )
