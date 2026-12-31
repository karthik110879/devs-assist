"""Background runs: progress, cancel, repo changes, the time limit, and shutdown."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from fake_llm import FakeChatModel, text_reply
from retrieval_world import World
from test_agent_loop import QUESTION, RAILS, READ, SUBMIT, Script, _never

from app.connectors.llm.base import LLMUnavailable
from app.engine import query
from app.engine.agent import Budget
from app.engine.query import QueryJob, QueryRunner
from app.engine.store import conversations as store
from app.engine.store.postgres import delete_repo


class Runs:
    """One repo with a query that is saved but not started."""

    def __init__(self, *script: Script) -> None:
        self.world = World()
        self.repo = asyncio.run(self.world.add("shop", RAILS))
        self.pool = self.world.pool
        self.model = FakeChatModel(*script)
        self.runner = QueryRunner()
        self.query_id, self.conversation_id = asyncio.run(
            store.create_query(
                self.pool,
                conversation_id=None,
                repo_ids=[self.repo.repo_id],
                snapshots=[],
                request={"question": QUESTION, "mode": "auto"},
                max_active=1,
            )
        )

    def start(self) -> asyncio.Task[None]:
        job = QueryJob(
            self.query_id,
            self.conversation_id,
            QUESTION,
            (self.repo,),
            "auto",
            (),
            True,
            Budget(),
            Budget(),
        )
        self.runner.start(job, self.world.toolbox(self.repo), self.model)
        return self.runner._tasks[self.query_id]

    def run(self, meanwhile: Callable[["Runs"], Awaitable[Any]] | None = None) -> dict[str, Any]:
        async def together() -> None:
            task = self.start()
            if meanwhile is not None:
                while not self.model.requests:
                    await asyncio.sleep(0.005)
                await meanwhile(self)
            await asyncio.wait({task}, timeout=10)
            assert task.done() and not self.runner._tasks

        asyncio.run(together())
        return self.row

    @property
    def row(self) -> dict[str, Any]:
        return self.pool.queries[self.query_id]


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(query, "PROGRESS_SECONDS", 0.02)
    monkeypatch.setattr(query, "SAVE_WAIT_SECONDS", 0.0)


async def _ingest_again(runs: Runs) -> None:
    runs.pool.repositories[runs.repo.repo_id]["last_ingested_at"] = datetime.now(UTC)


def test_a_finished_query_is_saved() -> None:
    row = Runs(READ, SUBMIT).run()
    assert row["status"] == "completed" and row["error"] is None
    assert row["result"]["answer"] == "Job tracks it [1]"
    assert row["steps"][-1]["tool"] == "read_code" and row["usage"]["turns"] == 2
    assert row["evidence"]["turns"][0]["question"] == QUESTION
    assert row["started_at"] and row["finished_at"]


def test_progress_is_saved_while_it_runs() -> None:
    seen: list[dict[str, Any]] = []

    async def look(runs: Runs) -> None:
        await asyncio.sleep(0.1)
        seen.append(dict(runs.row))
        await store.cancel_query(runs.pool, runs.query_id)
        runs.runner.cancel(runs.query_id)

    row = Runs(_never).run(look)
    assert seen[0]["status"] == "running" and seen[0]["steps"][0]["tool"] == "repo_overview"
    assert row["status"] == "cancelled" and row["steps"] == seen[0]["steps"]
    assert row["result"] is None and row["evidence"] is None


def test_a_cancel_in_the_database_is_enough() -> None:
    row = Runs(_never).run(lambda runs: store.cancel_query(runs.pool, runs.query_id))
    assert row["status"] == "cancelled"


def test_a_query_cancelled_before_it_starts_sends_nothing() -> None:
    runs = Runs()
    asyncio.run(store.cancel_query(runs.pool, runs.query_id))
    assert runs.run()["status"] == "cancelled" and not runs.model.requests


def test_a_new_ingest_stops_the_query() -> None:
    row = Runs(_never).run(_ingest_again)
    assert row["status"] == "failed" and "shop changed during the query" in row["error"]


def test_a_new_ingest_at_the_last_moment_voids_the_result() -> None:
    runs = Runs()

    async def answer() -> Any:
        await _ingest_again(runs)
        return SUBMIT

    runs.model = FakeChatModel(answer)
    row = runs.run()
    assert row["status"] == "failed" and row["result"] is None


def test_a_new_ingest_explains_a_failure() -> None:
    runs = Runs()

    async def fail() -> Any:
        await _ingest_again(runs)
        raise LLMUnavailable("fake")

    runs.model = FakeChatModel(fail)
    assert "changed during the query" in runs.run()["error"]


def test_a_deleted_repo_ends_the_query() -> None:
    runs = Runs(_never)

    async def together() -> None:
        task = runs.start()
        while not runs.model.requests:
            await asyncio.sleep(0.005)
        await delete_repo(runs.pool, runs.repo.repo_id)
        await asyncio.wait_for(task, 5)

    asyncio.run(together())
    assert not runs.pool.queries


def test_a_provider_failure_has_a_reason() -> None:
    row = Runs(LLMUnavailable("fake")).run()
    assert row["status"] == "failed" and "provider is unavailable" in row["error"]


def test_a_hung_run_is_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(query, "GRACE_SECONDS", -179.9)
    row = Runs(_never).run()
    assert (row["status"], row["error"]) == ("failed", query.TIMED_OUT)


def test_an_unexpected_error_is_not_shown(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_args: Any, **_options: Any) -> None:
        raise RuntimeError("class Secret")

    monkeypatch.setattr(query, "result_json", broken)
    with caplog.at_level(logging.DEBUG, logger="app"):
        row = Runs(SUBMIT).run()
    assert row["error"] == query.QUERY_FAILED
    assert "RuntimeError" in caplog.text and "Secret" not in caplog.text


def test_a_short_outage_does_not_lose_the_result(monkeypatch: pytest.MonkeyPatch) -> None:
    real, calls = store.finish_query, []

    async def flaky(*args: Any, **options: Any) -> bool:
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError
        return await real(*args, **options)

    monkeypatch.setattr(query, "finish_query", flaky)
    assert Runs(SUBMIT).run()["status"] == "completed" and len(calls) == 3


def test_progress_that_cannot_be_saved_does_not_stop_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(*_args: Any) -> bool:
        raise ConnectionError

    async def slow() -> Any:
        await asyncio.sleep(0.1)
        return SUBMIT

    monkeypatch.setattr(query, "save_query_progress", broken)
    assert Runs(slow).run()["status"] == "completed"


def test_text_that_postgres_refuses_is_cleaned() -> None:
    text = "Null \0 half \ud800 whole \U0001f600 [E1]"
    row = Runs(text_reply(text), text_reply(text)).run()
    assert row["result"]["answer"] == "Null  half  whole \U0001f600 [1]"


def test_shutdown_marks_what_was_running() -> None:
    runs = Runs(_never)

    async def together() -> None:
        runs.start()
        while not runs.model.requests:
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)
        await runs.runner.stop(runs.pool)

    asyncio.run(together())
    assert (runs.row["status"], runs.row["error"]) == ("failed", store.INTERRUPTED_QUERY)
    assert runs.row["steps"]


def test_stopping_an_idle_runner_touches_nothing() -> None:
    asyncio.run(QueryRunner().stop(None))


def test_logs_hold_only_names_and_numbers(caplog: pytest.LogCaptureFixture) -> None:
    runs = Runs(READ, SUBMIT)
    with caplog.at_level(logging.DEBUG, logger="app"):
        runs.run()
    assert str(runs.query_id) in caplog.text and "read_code" in caplog.text
    assert "answered" in caplog.text and isinstance(runs.query_id, UUID)
    for private in ("published", "Job tracks", "app/models", "class Job"):
        assert private not in caplog.text
