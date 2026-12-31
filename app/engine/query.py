"""Run queries in the background, save their progress, and stop them.

One server process runs all queries of a database, as ingest already assumes.
"""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any
from uuid import UUID

from asyncpg import Pool

from app.connectors.llm.base import ChatModel
from app.engine.agent import (
    Budget,
    Investigation,
    InvestigationFailed,
    Memory,
    Mode,
    RunUsage,
    Step,
    Toolbox,
    dump_memory,
    load_memory,
    result_json,
)
from app.engine.retrieval.errors import SnapshotChanged
from app.engine.retrieval.scope import PinnedRepo, verify_scope
from app.engine.store.conversations import (
    fail_interrupted_queries,
    finish_query,
    latest_memory,
    save_query_progress,
    start_query,
)

logger = logging.getLogger(__name__)

PROGRESS_SECONDS = 2.0
# A run ends by itself at its time limit. This only stops one that hangs.
GRACE_SECONDS = 60.0
SAVE_ATTEMPTS = 5
SAVE_WAIT_SECONDS = 2.0
STOP_SECONDS = 5.0

QUERY_FAILED = "The query failed"
TIMED_OUT = "The query took too long and was stopped"


@dataclass(frozen=True)
class QueryJob:
    """Everything one background run needs."""

    query_id: UUID
    conversation_id: UUID
    question: str
    repos: tuple[PinnedRepo, ...]
    mode: Mode
    focus_paths: tuple[str, ...]
    allow_clarification: bool
    budget: Budget
    plan_budget: Budget


class _Ended(Exception):
    """The query was cancelled or deleted, so nothing more is saved."""


class QueryRunner:
    """Holds the running queries, so that they can be cancelled and stopped."""

    def __init__(self) -> None:
        self._tasks: dict[UUID, asyncio.Task[None]] = {}

    def start(self, job: QueryJob, toolbox: Toolbox, model: ChatModel) -> None:
        # Starting is not awaited, so nothing can come between saving a query and running it.
        task = asyncio.create_task(run_query(job, toolbox, model))
        self._tasks[job.query_id] = task
        task.add_done_callback(lambda _: self._tasks.pop(job.query_id, None))

    def cancel(self, query_id: UUID) -> None:
        """Stop the work of a query that is already marked as cancelled."""
        task = self._tasks.get(query_id)
        if task is not None:
            task.cancel()

    async def stop(self, pool: Pool | None, timeout: float = STOP_SECONDS) -> None:
        """Stop every query at shutdown. If they cannot be marked now, the next startup does it."""
        tasks = list(self._tasks.values())
        if not tasks:
            return
        for task in tasks:
            task.cancel()
        try:
            async with asyncio.timeout(timeout):
                await asyncio.gather(*tasks, return_exceptions=True)
                await fail_interrupted_queries(pool)
        except Exception as error:
            logger.warning("Stopped queries were not marked: %s", type(error).__name__)


async def run_query(job: QueryJob, toolbox: Toolbox, model: ChatModel) -> None:
    """Investigate, and save how it ends. Only cancellation is raised."""
    pool, query_id = toolbox.pool, job.query_id
    steps: list[Step] = []
    usage = RunUsage()
    result: dict[str, Any] | None = None
    memory: dict[str, Any] | None = None
    error: str | None = None
    try:
        if not await start_query(pool, query_id):
            return
        logger.info("Query %s started", query_id)
        saved = await latest_memory(pool, job.conversation_id)
        investigation = _prepare(job, toolbox, model, load_memory(saved) if saved else None)
        steps, usage = investigation.steps, investigation.usage
        seconds = max(job.budget.seconds, job.plan_budget.seconds) + GRACE_SECONDS
        async with asyncio.timeout(seconds):
            ending = await _watch(investigation, job, pool)
            await verify_scope(pool, job.repos)
        result = result_json(ending, usage, model)
        memory = dump_memory(investigation.remember(ending))
    except _Ended:
        logger.info("Query %s was cancelled or deleted", query_id)
        return
    except SnapshotChanged as changed:
        error = str(changed)
    except InvestigationFailed as failed:
        error = await _repo_change(pool, job.repos) or str(failed)
    except TimeoutError:
        error = TIMED_OUT
    except Exception as unexpected:
        # The error or its traceback could quote source text.
        logger.error("Query %s failed: %s", query_id, type(unexpected).__name__)
        error = QUERY_FAILED
    if not await _save_end(pool, query_id, steps, usage, result, memory, error):
        return
    logger.info(
        "Query %s ended: %s, tools %s, %d ms in tools, %d requests, %d tokens in, %d out",
        query_id,
        result["usage"]["stop_reason"] if result else "failed",
        ",".join(step.tool for step in steps) or "none",
        sum(step.duration_ms for step in steps),
        usage.turns,
        usage.input_tokens,
        usage.output_tokens,
    )


def _prepare(
    job: QueryJob, toolbox: Toolbox, model: ChatModel, memory: Memory | None
) -> Investigation:
    return Investigation(
        job.question,
        toolbox,
        model,
        mode=job.mode,
        budget=job.budget,
        plan_budget=job.plan_budget,
        focus_paths=job.focus_paths,
        allow_clarification=job.allow_clarification,
        memory=memory,
    )


async def _watch(investigation: Investigation, job: QueryJob, pool: Pool | None) -> Any:
    """Wait for the investigation. Save new steps, and stop it once its result has no use."""
    task = asyncio.create_task(investigation.run())
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=PROGRESS_SECONDS)
            if done:
                return task.result()
            await _check_progress(investigation, job, pool)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _check_progress(investigation: Investigation, job: QueryJob, pool: Pool | None) -> None:
    try:
        is_running = await save_query_progress(
            pool,
            job.query_id,
            _storable([asdict(step) for step in investigation.steps]),
            asdict(investigation.usage),
        )
        if is_running:
            await verify_scope(pool, job.repos)
    except SnapshotChanged:
        raise
    except Exception as error:
        # Postgres may be back at the next check. The end of the query is saved more firmly.
        logger.warning("Progress of query %s was not saved: %s", job.query_id, type(error).__name__)
        return
    if not is_running:
        raise _Ended


async def _repo_change(pool: Pool | None, repos: Sequence[PinnedRepo]) -> str | None:
    """A re-ingest removes the code while the query reads it, so it explains most failures."""
    try:
        await verify_scope(pool, repos)
    except SnapshotChanged as changed:
        return str(changed)
    except Exception:
        return None
    return None


async def _save_end(
    pool: Pool | None,
    query_id: UUID,
    steps: Sequence[Step],
    usage: RunUsage,
    result: dict[str, Any] | None,
    memory: dict[str, Any] | None,
    error: str | None,
) -> bool:
    """False if the query had already ended, or could not be saved at all."""
    for attempt in range(1, SAVE_ATTEMPTS + 1):
        try:
            return await finish_query(
                pool,
                query_id,
                steps=_storable([asdict(step) for step in steps]),
                usage=asdict(usage),
                result=_storable(result),
                memory=_storable(memory),
                error=error,
            )
        except Exception as failure:
            logger.warning("Query %s was not saved: %s", query_id, type(failure).__name__)
        if attempt < SAVE_ATTEMPTS:
            await asyncio.sleep(SAVE_WAIT_SECONDS * attempt)
    return False


def _storable(value: Any) -> Any:
    """Remove the characters that Postgres cannot store as JSON. A model can write any of them."""
    if isinstance(value, str):
        return value if is_storable(value) else "".join(filter(is_storable, value))
    if isinstance(value, dict):
        return {key: _storable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_storable(item) for item in value]
    return value


def is_storable(text: str) -> bool:
    return not any(char == "\0" or "\ud800" <= char <= "\udfff" for char in text)
