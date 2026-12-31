"""Conversation storage on the Postgres in `.env`. Run with `pytest -m live`.

The fake pool cannot prove the lock, the unique index, or the SQL. Each test works on a repo of its
own and deletes it at the end, together with its conversations.
"""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import pytest

from app.connectors.postgres import PostgresConnector
from app.core.config import Settings
from app.engine.store import conversations as store
from app.engine.store.errors import ConversationBusy, RepoGone, TooManyQueries
from app.engine.store.postgres import delete_repo
from app.engine.store.schema import ensure_schema

pytestmark = pytest.mark.live

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
NO_LIMIT = 1_000
Body = Callable[[Any, UUID], Awaitable[None]]


def _with_repo(body: Body) -> None:
    settings = Settings(_env_file=ENV_FILE)
    if not settings.postgres_configured:
        pytest.skip("No Postgres in .env")

    async def run() -> None:
        connector = PostgresConnector(settings)
        await connector.connect()
        pool, repo_id = connector.pool, uuid4()
        assert pool is not None
        try:
            await ensure_schema(pool)
            await ensure_schema(pool)
            await pool.execute(
                "INSERT INTO repositories (repo_id, name, git_url, status) VALUES ($1, $2, $3, $4)",
                repo_id,
                "live-test",
                f"https://example.com/{repo_id}.git",
                "ready",
            )
            await body(pool, repo_id)
        finally:
            await delete_repo(pool, repo_id)
            await connector.close()

    asyncio.run(run())


async def _create(
    pool: Any, repo_id: UUID, conversation_id: UUID | None = None, max_active: int = NO_LIMIT
) -> tuple[UUID, UUID]:
    return await store.create_query(
        pool,
        conversation_id=conversation_id,
        repo_ids=[repo_id],
        snapshots=[{"commit_sha": "abc"}],
        request={"question": "Where is \U0001f600?"},
        max_active=max_active,
    )


def test_the_life_of_a_conversation() -> None:
    async def body(pool: Any, repo_id: UUID) -> None:
        first, chat = await _create(pool, repo_id)
        assert await store.start_query(pool, first)
        assert not await store.start_query(pool, first)
        assert await store.save_query_progress(pool, first, [{"tool": "a"}], {"turns": 1})
        ending: dict[str, Any] = {"steps": [{"tool": "a"}], "usage": {"turns": 2}}
        result = {"kind": "answer", "plan": None}
        assert await store.finish_query(pool, first, **ending, result=result, memory={"n": 1})
        assert not await store.finish_query(pool, first, **ending, error="late")
        assert not await store.cancel_query(pool, first)

        second, _ = await _create(pool, repo_id, chat)
        assert await store.cancel_query(pool, second)
        assert not await store.save_query_progress(pool, second, [], {})
        third, _ = await _create(pool, repo_id, chat)
        assert await store.finish_query(pool, third, **ending, error="No reply")

        row = await store.get_query(pool, first)
        assert row is not None and row["result"] == result and row["usage"] == {"turns": 2}
        assert row["request"] == {"question": "Where is \U0001f600?"} and row["finished_at"]
        turns = await store.list_turns(pool, chat)
        assert [turn["status"] for turn in turns] == ["completed", "cancelled", "failed"]
        assert await store.latest_memory(pool, chat) == {"n": 1}
        conversation = await store.get_conversation(pool, chat)
        assert conversation is not None and conversation["repo_ids"] == [repo_id]

        await _create(pool, repo_id, chat)
        assert await delete_repo(pool, repo_id)
        assert await store.get_conversation(pool, chat) is None
        assert await store.get_query(pool, first) is None
        with pytest.raises(RepoGone):
            await _create(pool, repo_id)

    _with_repo(body)


def test_requests_at_the_same_moment() -> None:
    async def body(pool: Any, repo_id: UUID) -> None:
        first, chat = await _create(pool, repo_id)
        await store.cancel_query(pool, first)
        same = await asyncio.gather(
            *(_create(pool, repo_id, chat) for _ in range(4)), return_exceptions=True
        )
        assert sorted(type(item).__name__ for item in same) == [
            *["ConversationBusy"] * 3,
            "tuple",
        ]
        active = await pool.fetchval(
            "SELECT count(*) FROM queries WHERE status IN ('queued', 'running')"
        )
        new = await asyncio.gather(
            *(_create(pool, repo_id, max_active=active + 1) for _ in range(4)),
            return_exceptions=True,
        )
        assert sum(isinstance(item, TooManyQueries) for item in new) == 3
        assert sum(isinstance(item, ConversationBusy) for item in new) == 0

    _with_repo(body)


def test_the_index_allows_one_unfinished_query() -> None:
    async def body(pool: Any, repo_id: UUID) -> None:
        _, chat = await _create(pool, repo_id)
        with pytest.raises(asyncpg.UniqueViolationError):
            await pool.execute(
                "INSERT INTO queries (query_id, conversation_id, request, status) "
                "VALUES ($1, $2, '{}', 'running')",
                uuid4(),
                chat,
            )

    _with_repo(body)
