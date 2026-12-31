"""LLM settings, the factory, the health check and logging."""

import asyncio
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from fake_llm import FakeChatModel
from fastapi.testclient import TestClient
from llm_samples import API_KEY, PROVIDERS, FakeNetwork, ProviderSample
from pydantic import ValidationError

from app.connectors.base import ConnectorNotConfigured
from app.connectors.llm.base import LLMAuthError, LLMUnavailable, UserMessage
from app.connectors.llm.connector import LLMConnector
from app.connectors.llm.factory import create_chat_model
from app.connectors.llm.limits import LimitedModel
from app.connectors.postgres import PostgresConnector
from app.connectors.registry import build_registry
from app.core.config import Settings
from app.core.logging import setup_logging
from app.main import create_app


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)


def _connector(settings: Settings, clock: Any = lambda: 0.0) -> LLMConnector:
    return LLMConnector(settings, PostgresConnector(settings), clock=clock)


def test_defaults_match_the_gemini_free_tier() -> None:
    settings = _settings()

    assert settings.llm_provider == "gemini"
    assert settings.llm_model_name == "gemini-4-hydrogen"
    assert (settings.llm_requests_per_minute, settings.llm_requests_per_day) == (5, 20)
    assert not settings.llm_configured


def test_blank_values_count_as_unset() -> None:
    settings = _settings(
        llm_provider=" ",
        llm_model="",
        gemini_api_key="  ",
        llm_reasoning_effort="",
        llm_max_output_tokens="",
        llm_requests_per_minute="",
        llm_requests_per_day="",
    )

    assert settings == _settings()


def test_only_the_chosen_provider_counts() -> None:
    assert _settings(gemini_api_key="k").llm_configured
    assert not _settings(openai_api_key="k").llm_configured
    assert not _settings(llm_provider="openai", openai_api_key="k").llm_configured
    assert not _settings(llm_provider="anthropic", llm_model="m").llm_configured
    assert _settings(llm_provider="OpenAI", llm_model="m", openai_api_key="k").llm_configured


def test_an_unknown_provider_stops_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "mistral")
    monkeypatch.setenv("GEMINI_API_KEY", API_KEY)

    with pytest.raises(ValidationError, match="llm_provider") as caught:
        create_app()
    assert API_KEY not in str(caught.value)


@pytest.mark.parametrize("sample", PROVIDERS, ids=lambda sample: sample.name)
def test_factory_builds_each_provider(sample: ProviderSample) -> None:
    settings = _settings(
        llm_provider=sample.name, llm_model="some-model", **{f"{sample.name}_api_key": API_KEY}
    )

    model = create_chat_model(settings, pool=lambda: None)

    assert (model.provider, model.model) == (sample.name, "some-model")
    asyncio.run(model.close())


def test_factory_needs_a_key() -> None:
    with pytest.raises(ConnectorNotConfigured):
        create_chat_model(_settings(), pool=lambda: None)


def test_app_is_ready_without_llm_settings(client: TestClient) -> None:
    response = client.get("/api/v1/health/ready")

    assert response.status_code == 200
    assert response.json()["checks"]["llm"]["status"] == "not_configured"


def test_registry_starts_the_llm_after_postgres() -> None:
    registry = build_registry(_settings(gemini_api_key=API_KEY))

    assert list(registry._connectors) == ["neo4j", "postgres", "llm"]

    async def run() -> None:
        await registry.start()
        connector = registry.get("llm")
        assert connector.model.model == "gemini-4-hydrogen"
        await registry.stop()
        assert connector.model is None

    asyncio.run(run())


def _with_fake_model(
    monkeypatch: pytest.MonkeyPatch, fake: Any, clock: Any = lambda: 0.0
) -> LLMConnector:
    model = LimitedModel(fake, per_minute=0, per_day=0, pool=lambda: None)
    monkeypatch.setattr(
        "app.connectors.llm.connector.create_chat_model", lambda *_args, **_kwargs: model
    )
    return _connector(_settings(gemini_api_key=API_KEY), clock)


def test_ping_caches_success_for_five_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    fake = FakeChatModel()
    connector = _with_fake_model(monkeypatch, fake, lambda: now[0])

    async def run() -> None:
        await connector.connect()
        for moment, checks in ((0.0, 1), (299.0, 1), (300.0, 2)):
            now[0] = moment
            await connector.ping()
            assert fake.checks == checks
        await connector.close()

    asyncio.run(run())
    assert fake.closed
    assert fake.requests == []


def test_ping_caches_failure_for_thirty_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    fake = FakeChatModel(check_error=LLMAuthError("fake", status=401))
    connector = _with_fake_model(monkeypatch, fake, lambda: now[0])

    async def run() -> None:
        await connector.connect()
        for moment in (0.0, 29.0):
            now[0] = moment
            with pytest.raises(LLMAuthError):
                await connector.ping()
        assert fake.checks == 1
        fake.check_error = None
        now[0] = 30.0
        await connector.ping()
        await connector.close()

    asyncio.run(run())


def test_a_slow_lookup_finishes_after_the_health_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()

    class SlowModel(FakeChatModel):
        async def check(self) -> None:
            await super().check()
            await release.wait()

    fake = SlowModel()
    connector = _with_fake_model(monkeypatch, fake)

    async def run() -> None:
        await connector.connect()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(connector.ping(), timeout=0.01)
        release.set()
        await connector.ping()
        await connector.close()

    asyncio.run(run())
    assert fake.checks == 1


def test_a_failing_llm_makes_readiness_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatModel(check_error=LLMUnavailable("fake", status=503))
    connector = _with_fake_model(monkeypatch, fake)
    registry = build_registry(_settings())
    registry.register(connector)
    monkeypatch.setattr("app.main.build_registry", lambda _settings: registry)

    with TestClient(create_app()) as client:
        response = client.get("/api/v1/health/ready")

    assert response.status_code == 503
    assert response.json()["checks"]["llm"]["status"] == "failed"


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.mark.usefixtures("restore_logging")
@pytest.mark.parametrize("sample", PROVIDERS, ids=lambda sample: sample.name)
def test_debug_logs_hold_no_prompt_or_key(
    sample: ProviderSample, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_logging(_settings(log_level="DEBUG"))
    prompt = "PRIVATE-PROMPT"
    network = FakeNetwork(
        (503, sample.error_body("overloaded", f"{prompt} {API_KEY}"), {}),
        (200, sample.text, {}),
    )

    async def no_wait(_seconds: float) -> None:
        return None

    model = LimitedModel(
        sample.adapter(network), per_minute=0, per_day=0, pool=lambda: None, sleep=no_wait
    )
    asyncio.run(model.complete(prompt, [UserMessage(prompt)], []))

    output = capsys.readouterr().out
    assert "LLM attempt 1 of 3 failed" in output
    assert "status=503" in output
    for private in (prompt, API_KEY, "Hello"):
        assert private not in output
