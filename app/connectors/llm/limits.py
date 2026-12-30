"""Pacing, the daily request count and retries, shared by every provider."""

import asyncio
import logging
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace

import asyncpg
from asyncpg import Pool

from app.connectors.llm.base import (
    LLMError,
    LLMQuotaExhausted,
    LLMRateLimited,
    LLMUsageUnavailable,
    Message,
    ModelAdapter,
    ModelReply,
    Tool,
)

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
MAX_WAIT_SECONDS = 60.0

_WINDOW_SECONDS = 60.0
_RATE_LIMIT_BACKOFF_SECONDS = 10.0
_FAILURE_BACKOFF_SECONDS = 2.0
_USAGE_TIMEOUT_SECONDS = 10

# Gemini resets its daily quota at midnight Pacific. Postgres works out the day because
# Windows ships no time zone data for Python.
_TODAY = "(now() AT TIME ZONE 'America/Los_Angeles')::date"

COUNT_REQUEST = f"""
    INSERT INTO llm_usage (provider, model, day, requests)
    VALUES ($1, $2, {_TODAY}, 1)
    ON CONFLICT (provider, model, day) DO UPDATE
    SET requests = llm_usage.requests + 1, updated_at = now()
    WHERE llm_usage.requests < $3
    RETURNING requests
"""

MARK_EXHAUSTED = f"""
    INSERT INTO llm_usage (provider, model, day, requests)
    VALUES ($1, $2, {_TODAY}, $3)
    ON CONFLICT (provider, model, day) DO UPDATE
    SET requests = GREATEST(llm_usage.requests, $3), updated_at = now()
    RETURNING requests
"""


COUNT_TODAY = f"""
    SELECT requests FROM llm_usage
    WHERE provider = $1 AND model = $2 AND day = {_TODAY}
"""


class LimitedModel:
    """Wraps one adapter. A limit of 0 is off."""

    def __init__(
        self,
        adapter: ModelAdapter,
        *,
        per_minute: int,
        per_day: int,
        pool: Callable[[], Pool | None],
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self.provider = adapter.provider
        self.model = adapter.model
        self._adapter = adapter
        self._per_minute = per_minute
        self._per_day = per_day
        self._pool = pool
        self._clock = clock
        self._sleep = sleep
        self._jitter = jitter
        self._sent: deque[float] = deque()
        self._turnstile = asyncio.Lock()

    async def complete(
        self, system: str, messages: Sequence[Message], tools: Sequence[Tool]
    ) -> ModelReply:
        attempt = 1
        while True:
            await self._admit()
            try:
                reply = await self._adapter.complete(system, messages, tools)
                return replace(reply, attempts=attempt)
            except LLMQuotaExhausted as error:
                if error.daily and self._per_day:
                    await self._mark_exhausted()
                raise
            except LLMError as error:
                wait = self._retry_wait(error, attempt)
                if wait is None:
                    raise
                logger.warning(
                    "LLM attempt %d of %d failed (%s: %s); retrying in %.1fs",
                    attempt,
                    MAX_ATTEMPTS,
                    type(error).__name__,
                    error,
                    wait,
                )
            await self._sleep(wait)
            attempt += 1

    async def requests_left(self) -> int | None:
        """How many requests today's limit still allows, or None if there is no limit."""
        if not self._per_day:
            return None
        used = await self._query_usage(COUNT_TODAY, self.provider, self.model)
        return max(0, self._per_day - (used or 0))

    async def check(self) -> None:
        await self._adapter.check()

    async def close(self) -> None:
        await self._adapter.close()

    async def _admit(self) -> None:
        """Wait for a free slot, then count the request. A refused request takes no slot."""
        async with self._turnstile:
            if self._per_minute:
                await self._wait_for_slot()
            if self._per_day:
                await self._count_request()
            if self._per_minute:
                self._sent.append(self._clock())

    async def _wait_for_slot(self) -> None:
        while True:
            now = self._clock()
            while self._sent and now - self._sent[0] >= _WINDOW_SECONDS:
                self._sent.popleft()
            if len(self._sent) < self._per_minute:
                return
            await self._sleep(self._sent[0] + _WINDOW_SECONDS - now)

    async def _count_request(self) -> None:
        if await self._update_usage(COUNT_REQUEST) is None:
            raise LLMQuotaExhausted(self.provider, code="daily_limit_reached", daily=True)

    async def _mark_exhausted(self) -> None:
        """Stop later calls early. Failing to do so must not hide the provider's error."""
        try:
            await self._update_usage(MARK_EXHAUSTED)
        except LLMUsageUnavailable:
            logger.warning("Could not record that the %s daily quota is used up", self.provider)

    async def _update_usage(self, statement: str) -> int | None:
        return await self._query_usage(statement, self.provider, self.model, self._per_day)

    async def _query_usage(self, statement: str, *args: object) -> int | None:
        pool = self._pool()
        if pool is None:
            raise LLMUsageUnavailable(self.provider, code="postgres_unavailable")
        try:
            async with asyncio.timeout(_USAGE_TIMEOUT_SECONDS):
                return await pool.fetchval(statement, *args)
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as error:
            logger.warning("LLM usage query failed: %s", type(error).__name__)
            raise LLMUsageUnavailable(self.provider, code="postgres_unavailable") from None

    def _retry_wait(self, error: LLMError, attempt: int) -> float | None:
        if not error.retryable or attempt >= MAX_ATTEMPTS:
            return None
        if error.retry_after is not None:
            if error.retry_after > MAX_WAIT_SECONDS:
                return None
            return error.retry_after + self._jitter()
        is_rate_limit = isinstance(error, LLMRateLimited)
        base = _RATE_LIMIT_BACKOFF_SECONDS if is_rate_limit else _FAILURE_BACKOFF_SECONDS
        return base * 2 ** (attempt - 1) * (1 + self._jitter() / 2)
