"""Conversations and queries in the store, on the fake pool."""

import asyncio
from typing import Any
from uuid import UUID, uuid4

import pytest
from fake_postgres import FakePostgresPool

from app.engine.store import conversations as store
from app.engine.store.errors import (
    ConversationBusy,
    ConversationNotFound,
    PostgresUnavailable,
    RepoGone,
    TooManyQueries,
)
from app.engine.store.postgres import delete_repo

ENDED: dict[str, Any] = {"steps": [{"tool": "grep_code"}], "usage": {"turns": 2}}


@pytest.fixture
def pool() -> FakePostgresPool:
    return FakePostgresPool()


def _repo(pool: FakePostgresPool) -> UUID:
    repo_id = uuid4()
    pool.repositories[repo_id] = {"repo_id": repo_id, "status": "ready"}
    return repo_id


def _create(
    pool: Any, *repo_ids: UUID, conversation_id: UUID | None = None, max_active: int = 1
) -> tuple[UUID, UUID]:
    return asyncio.run(
        store.create_query(
            pool,
            conversation_id=conversation_id,
            repo_ids=repo_ids,
            snapshots=[{"commit_sha": "abc"}],
            request={"question": "Where?"},
            max_active=max_active,
        )
    )


def _finish(pool: Any, query_id: UUID, **more: Any) -> bool:
    return asyncio.run(store.finish_query(pool, query_id, **ENDED, **more))


def _status(pool: Any, query_id: UUID) -> str:
    row = asyncio.run(store.get_query(pool, query_id))
    assert row is not None
    return row["status"]


def test_the_life_of_a_query(pool: FakePostgresPool) -> None:
    query_id, conversation_id = _create(pool, _repo(pool))
    assert _status(pool, query_id) == "queued"
    assert asyncio.run(store.start_query(pool, query_id))
    assert not asyncio.run(store.start_query(pool, query_id))
    assert asyncio.run(store.save_query_progress(pool, query_id, [{"tool": "a"}], {"turns": 1}))
    assert _finish(pool, query_id, result={"kind": "answer"}, memory={"turns": []})
    assert _status(pool, query_id) == "completed"
    assert asyncio.run(store.latest_memory(pool, conversation_id)) == {"turns": []}
    (turn,) = asyncio.run(store.list_turns(pool, conversation_id))
    assert turn["request"] == {"question": "Where?"} and turn["result"] == {"kind": "answer"}


def test_a_conversation_runs_one_query_at_a_time(pool: FakePostgresPool) -> None:
    repo = _repo(pool)
    query_id, conversation_id = _create(pool, repo)
    # Checked before the overall limit, which is also reached.
    with pytest.raises(ConversationBusy):
        _create(pool, repo, conversation_id=conversation_id)
    with pytest.raises(TooManyQueries):
        _create(pool, repo)
    _create(pool, repo, max_active=2)
    _finish(pool, query_id)
    assert _create(pool, repo, conversation_id=conversation_id, max_active=2)[1] == conversation_id


def test_unknown_ids_write_nothing(pool: FakePostgresPool) -> None:
    with pytest.raises(RepoGone):
        _create(pool, uuid4())
    with pytest.raises(ConversationNotFound):
        _create(pool, _repo(pool), conversation_id=uuid4())
    assert not pool.conversations and not pool.queries
    assert asyncio.run(store.get_query(pool, uuid4())) is None
    assert asyncio.run(store.get_conversation(pool, uuid4())) is None
    with pytest.raises(PostgresUnavailable):
        _create(None, uuid4())


@pytest.mark.parametrize("started", [True, False])
def test_the_first_ending_wins(pool: FakePostgresPool, started: bool) -> None:
    query_id, _ = _create(pool, _repo(pool))
    if started:
        asyncio.run(store.start_query(pool, query_id))
    assert asyncio.run(store.cancel_query(pool, query_id))
    assert not _finish(pool, query_id) and not asyncio.run(store.cancel_query(pool, query_id))
    assert not asyncio.run(store.save_query_progress(pool, query_id, [], {}))
    assert not asyncio.run(store.start_query(pool, query_id))
    assert _status(pool, query_id) == "cancelled"


def test_only_completed_turns_leave_a_memory(pool: FakePostgresPool) -> None:
    repo = _repo(pool)
    query_id, conversation_id = _create(pool, repo)
    _finish(pool, query_id, memory={"number": 1})
    failed, _ = _create(pool, repo, conversation_id=conversation_id)
    _finish(pool, failed, error="No reply")
    assert _status(pool, failed) == "failed"
    assert asyncio.run(store.latest_memory(pool, conversation_id)) == {"number": 1}


def test_deleting_a_repo_deletes_its_conversations(pool: FakePostgresPool) -> None:
    first, second = _repo(pool), _repo(pool)
    both, _ = _create(pool, first, second, max_active=9)
    other, _ = _create(pool, second, max_active=9)
    assert asyncio.run(delete_repo(pool, first))
    assert set(pool.queries) == {other} and both not in pool.queries
    assert len(pool.conversations) == 1


def test_startup_fails_what_a_stopped_server_left(pool: FakePostgresPool) -> None:
    repo = _repo(pool)
    queued, _ = _create(pool, repo, max_active=9)
    running, _ = _create(pool, repo, max_active=9)
    done, _ = _create(pool, repo, max_active=9)
    asyncio.run(store.start_query(pool, running))
    asyncio.run(store.save_query_progress(pool, running, [{"tool": "a"}], {"turns": 1}))
    _finish(pool, done)
    assert asyncio.run(store.fail_interrupted_queries(pool)) == 2
    assert [_status(pool, item) for item in (queued, running, done)] == [
        "failed",
        "failed",
        "completed",
    ]
    row = asyncio.run(store.get_query(pool, running))
    assert row is not None and row["error"] == store.INTERRUPTED_QUERY
    assert row["steps"] == [{"tool": "a"}]
    assert asyncio.run(store.fail_interrupted_queries(pool)) == 0
