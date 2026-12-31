from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from asyncpg import Pool

from app.engine.store.postgres import require_pool

SOURCE_KINDS = ("code", "doc", "config")
SOURCE_COLUMNS = ("repo_id", "path", "kind", "language", "line_count", "content")


@dataclass(frozen=True)
class SourceFile:
    path: str
    kind: str
    language: str
    line_count: int
    content: str


async def replace_repo_sources(
    pool: Pool | None,
    repo_id: UUID,
    files: Sequence[SourceFile],
) -> None:
    """Swap the repo's stored sources for this set in one transaction."""
    pool = require_pool(pool)
    for item in files:
        if item.kind not in SOURCE_KINDS:
            raise ValueError(f"Unknown source kind: {item.kind}")
    records = [
        (repo_id, item.path, item.kind, item.language, item.line_count, item.content)
        for item in files
    ]
    async with pool.acquire() as connection:
        async with connection.transaction():
            await connection.execute(
                """
                DELETE FROM repo_sources
                WHERE repo_id = $1
                """,
                repo_id,
            )
            await connection.copy_records_to_table(
                "repo_sources", records=records, columns=SOURCE_COLUMNS
            )


async def get_repo_source(
    pool: Pool | None,
    repo_id: UUID,
    path: str,
) -> dict[str, Any] | None:
    pool = require_pool(pool)
    async with pool.acquire() as connection:
        row = await connection.fetchrow(
            """
            SELECT repo_id, path, kind, language, line_count, content
            FROM repo_sources
            WHERE repo_id = $1 AND path = $2
            """,
            repo_id,
            path,
        )
    return None if row is None else dict(row)


async def get_repo_sources(
    pool: Pool | None,
    repo_id: UUID,
    paths: Sequence[str],
) -> list[dict[str, Any]]:
    """Read many files in one query. Unknown paths are left out."""
    pool = require_pool(pool)
    async with pool.acquire() as connection:
        rows = await connection.fetch(
            """
            SELECT repo_id, path, kind, language, line_count, content
            FROM repo_sources
            WHERE repo_id = $1 AND path = ANY($2::text[])
            ORDER BY path
            """,
            repo_id,
            list(paths),
        )
    return [dict(row) for row in rows]


async def list_repo_sources(pool: Pool | None, repo_id: UUID) -> list[dict[str, Any]]:
    """List stored files without their content."""
    pool = require_pool(pool)
    async with pool.acquire() as connection:
        rows = await connection.fetch(
            """
            SELECT repo_id, path, kind, language, line_count
            FROM repo_sources
            WHERE repo_id = $1
            ORDER BY path
            """,
            repo_id,
        )
    return [dict(row) for row in rows]
