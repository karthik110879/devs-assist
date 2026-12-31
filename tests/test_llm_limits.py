import asyncio
from typing import Any

import pytest
from fake_llm import FakeChatModel, text_reply
from fake_postgres import FakePostgresPool

from app.connectors.llm.base import (
    LLMAuthError,
    LLMBadRequest,
    LLMError,
    LLMQuotaExhausted,
    LLMRateLimited,
    LLMTimeout,
    LLMUnavailable,
    LLMUsageUnavailable,
    ModelReply,
    UserMessage,
)
from app.connectors.llm.limits import LimitedModel


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


def _limited(
    adapter: FakeChatModel,
    clock: FakeClock,
    pool: Any = None,
    *,
    per_minute: int = 0,
    per_day: int = 0,
) -> LimitedModel:
    return LimitedModel(
        adapter,
        per_minute=per_minute,
        per_day=per_day,
        pool=lambda: pool,
        clock=clock,
        sleep=clock.sleep,
        jitter=lambda: 0.0,
    )


async def _ask(model: LimitedModel) -> ModelReply:
    return await model.complete("", [UserMessage("hi")], [])


def _replies(count: int) -> list[ModelReply]:
    return [text_reply(str(number)) for number in range(count)]


def test_a_burst_is_allowed_and_the_next_request_waits() -> None:
    clock = FakeClock()
    model = _limited(FakeChatModel(*_replies(4)), clock, per_minute=2)

    async def run() -> None:
        await _ask(model)
        clock.now += 10
        await _ask(model)
        assert clock.waits == []
        await _ask(model)
        assert clock.waits == [50.0]
        await _ask(model)
        assert clock.waits == [50.0, 10.0]

    asyncio.run(run())


def test_concurrent_requests_share_the_limit() -> None:
    clock = FakeClock()
    adapter = FakeChatModel(*_replies(5))
    model = _limited(adapter, clock, per_minute=2)

    async def run() -> None:
        await asyncio.gather(*(_ask(model) for _ in range(5)))

    asyncio.run(run())
    assert len(adapter.requests) == 5
    assert clock.waits == [60.0, 60.0]


def test_daily_cap_survives_a_restart_and_resets_the_next_day() -> None:
    clock = FakeClock()
    pool = FakePostgresPool()
    first = FakeChatModel(*_replies(2))
    second = FakeChatModel(*_replies(2))

    async def run() -> None:
        before = _limited(first, clock, pool, per_day=3)
        await _ask(before)
        await _ask(before)
        after = _limited(second, clock, pool, per_day=3)
        await _ask(after)
        with pytest.raises(LLMQuotaExhausted) as caught:
            await _ask(after)
        assert caught.value.daily
        pool.today = "the next day"
        await _ask(after)

    asyncio.run(run())
    assert (len(first.requests), len(second.requests)) == (2, 2)


def test_each_model_has_its_own_count() -> None:
    clock = FakeClock()
    pool = FakePostgresPool()

    async def run() -> None:
        for name in ("one", "two"):
            await _ask(_limited(FakeChatModel(*_replies(1), model=name), clock, pool, per_day=1))

    asyncio.run(run())


def test_a_refused_request_takes_no_minute_slot() -> None:
    clock = FakeClock()
    adapter = FakeChatModel(*_replies(1))
    model = _limited(adapter, clock, FakePostgresPool(), per_minute=2, per_day=1)

    async def run() -> None:
        await _ask(model)
        for _ in range(4):
            with pytest.raises(LLMQuotaExhausted):
                await _ask(model)

    asyncio.run(run())
    assert clock.waits == []


def test_retries_grow_and_every_attempt_counts() -> None:
    clock = FakeClock()
    pool = FakePostgresPool()
    adapter = FakeChatModel(LLMUnavailable("fake"), LLMRateLimited("fake"), text_reply("ok"))

    reply = asyncio.run(_ask(_limited(adapter, clock, pool, per_day=20)))

    assert reply.message.text == "ok"
    assert reply.attempts == 3
    assert clock.waits == [2.0, 20.0]
    assert list(pool.llm_usage.values()) == [3]


def test_gives_up_after_three_attempts() -> None:
    clock = FakeClock()
    adapter = FakeChatModel(*(LLMUnavailable("fake", status=503) for _ in range(4)))

    with pytest.raises(LLMUnavailable):
        asyncio.run(_ask(_limited(adapter, clock)))
    assert len(adapter.requests) == 3


def test_the_provider_delay_is_used_unless_it_is_too_long() -> None:
    clock = FakeClock()
    short = FakeChatModel(LLMRateLimited("fake", retry_after=33), text_reply("ok"))
    long = FakeChatModel(LLMRateLimited("fake", retry_after=61), text_reply("ok"))

    asyncio.run(_ask(_limited(short, clock)))
    with pytest.raises(LLMRateLimited):
        asyncio.run(_ask(_limited(long, clock)))

    assert clock.waits == [33.0]
    assert len(long.requests) == 1


@pytest.mark.parametrize(
    "error",
    [
        LLMAuthError("fake"),
        LLMBadRequest("fake"),
        LLMTimeout("fake"),
        LLMQuotaExhausted("fake"),
        LLMQuotaExhausted("fake", daily=True),
        LLMError("fake"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_never_retried(error: LLMError) -> None:
    clock = FakeClock()
    adapter = FakeChatModel(error, text_reply("ok"))

    with pytest.raises(type(error)):
        asyncio.run(_ask(_limited(adapter, clock)))
    assert len(adapter.requests) == 1
    assert clock.waits == []


def test_a_daily_quota_error_stops_later_requests() -> None:
    clock = FakeClock()
    adapter = FakeChatModel(LLMQuotaExhausted("fake", code="quota_exceeded", daily=True))
    model = _limited(adapter, clock, FakePostgresPool(), per_day=20)

    async def run() -> None:
        for code in ("quota_exceeded", "daily_limit_reached"):
            with pytest.raises(LLMQuotaExhausted, match=code):
                await _ask(model)

    asyncio.run(run())
    assert len(adapter.requests) == 1


def test_running_out_of_credit_does_not_use_up_the_day() -> None:
    pool = FakePostgresPool()
    adapter = FakeChatModel(LLMQuotaExhausted("fake", code="insufficient_quota"))

    with pytest.raises(LLMQuotaExhausted):
        asyncio.run(_ask(_limited(adapter, FakeClock(), pool, per_day=20)))
    assert list(pool.llm_usage.values()) == [1]


class _BrokenPool:
    async def fetchval(self, *_args: object) -> int:
        raise ConnectionRefusedError("postgres is down")


@pytest.mark.parametrize("pool", [None, _BrokenPool()], ids=["no pool", "broken pool"])
def test_uncounted_requests_are_refused(pool: Any) -> None:
    adapter = FakeChatModel(text_reply("ok"), text_reply("ok"))

    with pytest.raises(LLMUsageUnavailable):
        asyncio.run(_ask(_limited(adapter, FakeClock(), pool, per_day=20)))
    assert adapter.requests == []

    asyncio.run(_ask(_limited(adapter, FakeClock(), pool, per_day=0)))
    assert len(adapter.requests) == 1


def test_the_requests_left_today() -> None:
    pool = FakePostgresPool()
    model = _limited(FakeChatModel(*_replies(2)), FakeClock(), pool, per_day=2)

    async def run() -> None:
        assert await model.requests_left() == 2
        await _ask(model)
        assert await model.requests_left() == 1
        # Asking costs nothing, and a lower limit never gives a negative number.
        pool.llm_usage = dict.fromkeys(pool.llm_usage, 9)
        assert await model.requests_left() == 0

    asyncio.run(run())


def test_the_requests_left_without_a_limit_or_a_database() -> None:
    assert asyncio.run(_limited(FakeChatModel(), FakeClock()).requests_left()) is None
    with pytest.raises(LLMUsageUnavailable):
        asyncio.run(_limited(FakeChatModel(), FakeClock(), per_day=2).requests_left())
