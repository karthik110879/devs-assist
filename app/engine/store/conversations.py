"""Conversations and their queries in Postgres. The database decides every change of status."""

import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID, uuid4

from asyncpg import Pool, UniqueViolationError

from app.engine.store.errors import (
    ConversationBusy,
    ConversationNotFound,
    RepoGone,
    TooManyQueries,
)
from app.engine.store.postgres import require_pool

INTERRUPTED_QUERY = "The server stopped before the query finished. Ask again"
_JSON_COLUMNS = ("snapshots", "request", "steps", "result", "evidence", "usage")
# Any fixed number works. It keeps two requests from passing the limit on running queries together.
_CREATE_LOCK = 7_310_511


async def create_query(
    pool: Pool | None,
    *,
    conversation_id: UUID | None,
    repo_ids: Sequence[UUID],
    snapshots: Sequence[dict[str, Any]],
    request: dict[str, Any],
    max_active: int,
) -> tuple[UUID, UUID]:
    """Queue a query, and start a conversation if there is none. Returns both ids.

    Every check comes before the first write.
    """
    pool = require_pool(pool)
    query_id, is_new = uuid4(), conversation_id is None
    conversation_id = conversation_id or uuid4()
    async with pool.acquire() as connection:
        async with connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock($1)", _CREATE_LOCK)
            # A repo that is being deleted takes its conversations with it.
            repos = await connection.fetch(
                """
                SELECT repo_id FROM repositories
                WHERE repo_id = ANY($1::uuid[])
                FOR KEY SHARE
                """,
                list(repo_ids),
            )
            if len(repos) != len(repo_ids):
                raise RepoGone("Repository not found")
            if not is_new:
                found = await connection.fetchrow(
                    """
                    SELECT conversation_id FROM conversations
                    WHERE conversation_id = $1
                    FOR UPDATE
                    """,
                    conversation_id,
                )
                if found is None:
                    raise ConversationNotFound("Conversation not found")
            active = await connection.fetch(
                """
                SELECT conversation_id FROM queries
                WHERE status IN ('queued', 'running')
                """
            )
            # First, because with a limit of one the other error would always hide this one.
            if any(row["conversation_id"] == conversation_id for row in active):
                raise ConversationBusy("Another query is running in this conversation")
            if len(active) >= max_active:
                raise TooManyQueries("Too many queries are running. Try again when one has ended")

            encoded = json.dumps(list(snapshots))
            if is_new:
                await connection.execute(
                    """
                    INSERT INTO conversations (conversation_id, repo_ids, snapshots)
                    VALUES ($1, $2::uuid[], $3::jsonb)
                    """,
                    conversation_id,
                    list(repo_ids),
                    encoded,
                )
            else:
                await connection.execute(
                    """
                    UPDATE conversations
                    SET snapshots = $2::jsonb, updated_at = now()
                    WHERE conversation_id = $1
                    """,
                    conversation_id,
                    encoded,
                )
            try:
                await connection.execute(
                    """
                    INSERT INTO queries (query_id, conversation_id, request, status)
                    VALUES ($1, $2, $3::jsonb, 'queued')
                    """,
                    query_id,
                    conversation_id,
                    json.dumps(request),
                )
            except UniqueViolationError as error:
                raise ConversationBusy("Another query is running in this conversation") from error
    return query_id, conversation_id


async def get_query(pool: Pool | None, query_id: UUID) -> dict[str, Any] | None:
    """Everything but the memory, which can be large and is only for the next turn."""
    row = await require_pool(pool).fetchrow(
        """
        SELECT query_id, conversation_id, request, status, steps, result, usage, error,
               created_at, started_at, updated_at, finished_at
        FROM queries
        WHERE query_id = $1
        """,
        query_id,
    )
    return _decode(row) if row else None


async def get_conversation(pool: Pool | None, conversation_id: UUID) -> dict[str, Any] | None:
    row = await require_pool(pool).fetchrow(
        """
        SELECT conversation_id, repo_ids, snapshots, created_at, updated_at
        FROM conversations
        WHERE conversation_id = $1
        """,
        conversation_id,
    )
    return _decode(row) if row else None


async def list_turns(pool: Pool | None, conversation_id: UUID) -> list[dict[str, Any]]:
    """Every query of a conversation, oldest first."""
    rows = await require_pool(pool).fetch(
        """
        SELECT query_id, request, status, result, error, created_at, finished_at
        FROM queries
        WHERE conversation_id = $1
        ORDER BY created_at, query_id
        """,
        conversation_id,
    )
    return [_decode(row) for row in rows]


async def latest_memory(pool: Pool | None, conversation_id: UUID) -> dict[str, Any] | None:
    """What the newest completed turn left for the next one."""
    row = await require_pool(pool).fetchrow(
        """
        SELECT evidence FROM queries
        WHERE conversation_id = $1 AND status = 'completed' AND evidence IS NOT NULL
        ORDER BY finished_at DESC, query_id
        LIMIT 1
        """,
        conversation_id,
    )
    return _decode(row)["evidence"] if row else None


async def start_query(pool: Pool | None, query_id: UUID) -> bool:
    """False if the query was cancelled or deleted before it started."""
    row = await require_pool(pool).fetchrow(
        """
        UPDATE queries
        SET status = 'running', started_at = now(), updated_at = now()
        WHERE query_id = $1 AND status = 'queued'
        RETURNING status
        """,
        query_id,
    )
    return row is not None


async def save_query_progress(
    pool: Pool | None, query_id: UUID, steps: Sequence[dict[str, Any]], usage: dict[str, Any]
) -> bool:
    """False if the query no longer runs, because it was cancelled or its repo was deleted."""
    row = await require_pool(pool).fetchrow(
        """
        UPDATE queries
        SET steps = $2::jsonb, usage = $3::jsonb, updated_at = now()
        WHERE query_id = $1 AND status = 'running'
        RETURNING status
        """,
        query_id,
        json.dumps(list(steps)),
        json.dumps(usage),
    )
    return row is not None


async def finish_query(
    pool: Pool | None,
    query_id: UUID,
    *,
    steps: Sequence[dict[str, Any]],
    usage: dict[str, Any],
    result: dict[str, Any] | None = None,
    memory: dict[str, Any] | None = None,
    error: str | None = None,
) -> bool:
    """Complete a query, or fail it if there is an error. False if it had already ended."""
    row = await require_pool(pool).fetchrow(
        """
        UPDATE queries
        SET status = $2, steps = $3::jsonb, usage = $4::jsonb, result = $5::jsonb,
            evidence = $6::jsonb, error = $7, updated_at = now(), finished_at = now()
        WHERE query_id = $1 AND status IN ('queued', 'running')
        RETURNING status
        """,
        query_id,
        "completed" if error is None else "failed",
        json.dumps(list(steps)),
        json.dumps(usage),
        None if result is None else json.dumps(result),
        None if memory is None else json.dumps(memory),
        error,
    )
    return row is not None


async def cancel_query(pool: Pool | None, query_id: UUID) -> bool:
    """False if the query does not exist or had already ended."""
    row = await require_pool(pool).fetchrow(
        """
        UPDATE queries
        SET status = 'cancelled', updated_at = now(), finished_at = now()
        WHERE query_id = $1 AND status IN ('queued', 'running')
        RETURNING status
        """,
        query_id,
    )
    return row is not None


async def fail_interrupted_queries(pool: Pool | None) -> int:
    """Fail queries left unfinished by a previous process. Returns how many there were."""
    rows = await require_pool(pool).fetch(
        """
        UPDATE queries
        SET status = 'failed', error = $1, updated_at = now(), finished_at = now()
        WHERE status IN ('queued', 'running')
        RETURNING query_id
        """,
        INTERRUPTED_QUERY,
    )
    return len(rows)


def _decode(row: Any) -> dict[str, Any]:
    data = dict(row)
    for key in _JSON_COLUMNS:
        if isinstance(data.get(key), str):
            data[key] = json.loads(data[key])
    return data
