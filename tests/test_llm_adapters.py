"""One contract for every provider, run through the real SDKs over a fake network."""

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import pytest
from llm_samples import (
    ANTHROPIC,
    API_KEY,
    GEMINI,
    GEMINI_BAD_KEY,
    MODEL,
    OPENAI,
    PROVIDERS,
    FakeNetwork,
    ProviderSample,
    anthropic_message,
    gemini_interaction,
    gemini_text,
    openai_call,
    openai_response,
)

from app.connectors.llm.base import (
    AssistantMessage,
    LLMAuthError,
    LLMBadRequest,
    LLMError,
    LLMQuotaExhausted,
    LLMRateLimited,
    LLMTimeout,
    LLMUnavailable,
    ModelReply,
    Tool,
    ToolCall,
    ToolResult,
    ToolResultsMessage,
    Usage,
    UserMessage,
)

SEARCH = Tool(
    name="search",
    description="Search the code",
    parameters={"type": "object", "properties": {"query": {"type": "string"}}},
)
QUESTION = [UserMessage("Where is login?")]


@pytest.fixture(params=PROVIDERS, ids=lambda sample: sample.name)
def sample(request: pytest.FixtureRequest) -> ProviderSample:
    return request.param


def _ask(
    sample: ProviderSample, *answers: Any, messages: Any = QUESTION, **options: Any
) -> tuple[ModelReply, FakeNetwork]:
    network = FakeNetwork(*answers)
    adapter = sample.adapter(network, **options)
    return asyncio.run(adapter.complete("Be brief", messages, [SEARCH])), network


def _failure(sample: ProviderSample, answer: Any) -> LLMError:
    network = FakeNetwork(answer)
    with pytest.raises(LLMError) as caught:
        asyncio.run(sample.adapter(network).complete("", QUESTION, []))
    assert len(network.requests) == 1, "the SDK must not retry"
    return caught.value


def test_text_reply(sample: ProviderSample) -> None:
    reply, network = _ask(sample, (200, sample.text, {}))

    assert reply.message.text == "Hello"
    assert reply.message.tool_calls == ()
    assert reply.message.provider == sample.name
    assert reply.finish_reason == "stop"
    assert reply.usage == Usage(
        input_tokens=100, output_tokens=50, reasoning_tokens=30, cached_tokens=40
    )
    assert network.requests[0].url.host == sample.host
    assert network.requests[0].extensions["timeout"]["read"] == 120


def test_parallel_tool_calls_are_replayed_unchanged(sample: ProviderSample) -> None:
    reply, _ = _ask(sample, (200, sample.tool_calls, {}))

    assert reply.finish_reason == "tool_calls"
    assert reply.message.tool_calls == (
        ToolCall("a", "search", {"query": "login"}),
        ToolCall("b", "read", {"path": "a.rb"}),
    )

    results = ToolResultsMessage(
        (ToolResult("a", "search", "found"), ToolResult("b", "read", "no such file", True))
    )
    _, network = _ask(
        sample, (200, sample.text, {}), messages=[*QUESTION, reply.message, results]
    )

    body = network.bodies[0]
    assert sample.replayed(body) == sample.tool_calls_output
    sent = sample.results(body)
    id_key = "tool_use_id" if sample is ANTHROPIC else "call_id"
    assert [item[id_key] for item in sent] == ["a", "b"]
    if sample is OPENAI:
        assert [item["output"] for item in sent] == ["found", "Error: no such file"]
    else:
        assert [item["is_error"] for item in sent] == [False, True]


def test_a_note_follows_the_tool_results(sample: ProviderSample) -> None:
    reply, _ = _ask(sample, (200, sample.tool_calls, {}))
    results = ToolResultsMessage(
        (ToolResult("a", "search", "found"), ToolResult("b", "read", "text")), note="One left"
    )
    _, network = _ask(
        sample, (200, sample.text, {}), messages=[*QUESTION, reply.message, results]
    )

    body = network.bodies[0]
    if sample is ANTHROPIC:
        assert len(body["messages"]) == 3
        *sent, note = body["messages"][2]["content"]
        assert note == {"type": "text", "text": "One left"}
    else:
        *sent, note = body["input"][-3:]
        assert "One left" in str(note)
        assert note.get("role") == "user" or note["type"] == "user_input"
    assert len(sent) == 2
    assert all("One left" not in str(item) for item in sent)


def test_truncated_and_blocked_replies(sample: ProviderSample) -> None:
    truncated, _ = _ask(sample, (200, sample.truncated, {}))
    blocked, _ = _ask(sample, (200, sample.blocked, {}))

    assert (truncated.finish_reason, truncated.message.text) == ("truncated", "Hel")
    assert blocked.finish_reason == "blocked"


def test_text_from_another_provider_carries_over(sample: ProviderSample) -> None:
    earlier = AssistantMessage("other", "In sessions.rb", raw=[{"private": "format"}])
    _, network = _ask(
        sample, (200, sample.text, {}), messages=[*QUESTION, earlier, UserMessage("And logout?")]
    )

    sent = network.requests[0].content.decode()
    assert "In sessions.rb" in sent
    assert "private" not in sent


def test_tool_calls_from_another_provider_are_rejected(sample: ProviderSample) -> None:
    earlier = AssistantMessage("other", tool_calls=(ToolCall("a", "search", {}),), raw=[{}])
    network = FakeNetwork()

    with pytest.raises(LLMBadRequest, match="tool_calls_from_another_provider"):
        asyncio.run(sample.adapter(network).complete("", [*QUESTION, earlier], []))
    assert network.requests == []


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, LLMBadRequest),
        (401, LLMAuthError),
        (403, LLMAuthError),
        (404, LLMBadRequest),
        (408, LLMTimeout),
        (429, LLMRateLimited),
        (500, LLMUnavailable),
        (503, LLMUnavailable),
        (504, LLMTimeout),
        (529, LLMUnavailable),
    ],
)
def test_http_errors(sample: ProviderSample, status: int, expected: type[LLMError]) -> None:
    secret = "Where is login?"
    error = _failure(sample, (status, sample.error_body("some_code", secret), {}))

    assert type(error) is expected
    assert (error.provider, error.status, error.code) == (sample.name, status, "some_code")
    assert secret not in str(error)
    assert error.__suppress_context__


def test_retry_delay_is_read_as_seconds_or_a_date(sample: ProviderSample) -> None:
    body = sample.error_body("some_code")
    later = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)

    assert _failure(sample, (429, body, {"retry-after": "7"})).retry_after == 7
    assert 25 < _failure(sample, (429, body, {"retry-after": later})).retry_after <= 30
    assert _failure(sample, (429, body, {"retry-after": "soon"})).retry_after is None


def test_network_failures(sample: ProviderSample) -> None:
    library = sample.library

    assert type(_failure(sample, library.ReadTimeout("slow"))) is LLMTimeout
    assert type(_failure(sample, library.ConnectError("down"))) is LLMUnavailable


def test_check_reads_metadata_only(sample: ProviderSample) -> None:
    network = FakeNetwork((200, sample.metadata, {}), (404, sample.error_body("not_found"), {}))
    adapter = sample.adapter(network)

    async def run() -> None:
        await adapter.check()
        with pytest.raises(LLMBadRequest):
            await adapter.check()
        await adapter.close()

    asyncio.run(run())
    assert [request.method for request in network.requests] == ["GET", "GET"]
    assert network.requests[0].url.path.endswith(f"/models/{MODEL}")


def test_check_reports_network_failures(sample: ProviderSample) -> None:
    library = sample.library
    network = FakeNetwork(library.ReadTimeout("slow"), library.ConnectError("down"))
    adapter = sample.adapter(network)

    async def run() -> None:
        with pytest.raises(LLMTimeout):
            await adapter.check()
        with pytest.raises(LLMUnavailable):
            await adapter.check()

    asyncio.run(run())


def test_environment_cannot_redirect_requests(
    sample: ProviderSample, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    for name in ("GOOGLE_GEMINI_BASE_URL", "OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"):
        monkeypatch.setenv(name, "https://elsewhere.example")
    for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(name, "key-from-environment")

    _, network = _ask(sample, (200, sample.text, {}))

    request = network.requests[0]
    assert request.url.host == sample.host
    assert any(API_KEY in value for value in request.headers.values())
    assert not any("key-from-environment" in value for value in request.headers.values())


def test_gemini_request() -> None:
    _, network = _ask(GEMINI, (200, GEMINI.text, {}), effort="low", max_output_tokens=900)

    body = network.bodies[0]
    assert body["store"] is False
    assert body["system_instruction"] == "Be brief"
    assert body["generation_config"] == {"thinking_level": "low", "max_output_tokens": 900}
    assert body["tools"] == [
        {
            "type": "function",
            "name": "search",
            "description": "Search the code",
            "parameters": SEARCH.parameters,
        }
    ]
    assert "tool_choice" not in body


def test_openai_request() -> None:
    _, network = _ask(OPENAI, (200, OPENAI.text, {}), effort="high", max_output_tokens=900)

    body = network.bodies[0]
    assert body["store"] is False
    assert body["include"] == ["reasoning.encrypted_content"]
    assert body["instructions"] == "Be brief"
    assert body["reasoning"] == {"effort": "high"}
    assert body["max_output_tokens"] == 900
    assert body["tools"][0]["strict"] is False
    assert "tool_choice" not in body


def test_anthropic_request() -> None:
    _, network = _ask(ANTHROPIC, (200, ANTHROPIC.text, {}), effort="medium")
    _, limited = _ask(ANTHROPIC, (200, ANTHROPIC.text, {}), max_output_tokens=900)

    body = network.bodies[0]
    assert body["system"] == "Be brief"
    assert body["output_config"] == {"effort": "medium"}
    assert body["max_tokens"] == 16_000
    assert limited.bodies[0]["max_tokens"] == 900
    assert body["tools"][0]["input_schema"] == SEARCH.parameters
    assert "tool_choice" not in body


def test_blank_effort_sends_nothing(sample: ProviderSample) -> None:
    _, network = _ask(sample, (200, sample.text, {}))

    assert not {"generation_config", "reasoning", "output_config"} & network.bodies[0].keys()


def test_gemini_bad_key_is_an_auth_error_despite_its_400() -> None:
    error = _failure(GEMINI, (400, GEMINI_BAD_KEY, {}))

    assert type(error) is LLMAuthError
    assert error.code == "api_key_invalid"


def test_gemini_daily_quota_in_both_error_formats() -> None:
    named = _failure(GEMINI, (429, GEMINI.error_body("quota_exceeded"), {}))
    violation = {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}
    detailed = _failure(
        GEMINI,
        (
            429,
            {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                       "details": [{"violations": [violation]}]}},
            {},
        ),
    )

    for error in (named, detailed):
        assert isinstance(error, LLMQuotaExhausted)
        assert error.daily


def test_gemini_reads_the_retry_delay_from_error_details() -> None:
    violation = {"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}
    details = [{"violations": [violation]}, {"retryDelay": "21.5s"}]
    body = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": details}}

    error = _failure(GEMINI, (429, body, {}))

    assert type(error) is LLMRateLimited
    assert error.retry_after == 21.5


@pytest.mark.parametrize(
    ("code", "expected"), [("safety", "blocked"), ("malformed_tool_call", "malformed")]
)
def test_gemini_outcomes_arrive_as_an_http_error_or_a_failed_reply(
    code: str, expected: str
) -> None:
    failed = gemini_interaction("failed", [], errors=[{"code": code, "message": "no"}])

    as_error, _ = _ask(GEMINI, (400, GEMINI.error_body(code), {}))
    as_reply, _ = _ask(GEMINI, (200, failed, {}))

    assert as_error.finish_reason == as_reply.finish_reason == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (gemini_interaction("failed", [], errors=[{"code": "internal"}]), LLMUnavailable),
        (gemini_interaction("failed", []), LLMUnavailable),
        (
            gemini_interaction("failed", [], errors=[{"code": "too_many_requests"}]),
            LLMRateLimited,
        ),
        (
            gemini_interaction("failed", [], errors=[{"code": "quota_exceeded"}]),
            LLMQuotaExhausted,
        ),
        (
            gemini_interaction(
                "completed", [{"type": "model_output", "error": {"code": 13, "message": "x"}}]
            ),
            LLMUnavailable,
        ),
    ],
)
def test_gemini_failed_replies(body: dict[str, Any], expected: type[LLMError]) -> None:
    assert type(_failure(GEMINI, (200, body, {}))) is expected


def test_gemini_output_count_includes_thinking_either_way() -> None:
    included = gemini_interaction("completed", [gemini_text("Hello")])
    included["usage"]["total_output_tokens"] = 50

    apart, _ = _ask(GEMINI, (200, GEMINI.text, {}))
    together, _ = _ask(GEMINI, (200, included, {}))

    assert apart.usage.output_tokens == together.usage.output_tokens == 50


def test_openai_bad_arguments_keep_the_call_id() -> None:
    output = [
        openai_call("a", "search", '{"query": '),
        openai_call("b", "search", '["login"]'),
        openai_call("c", "search", '{"query": "login"}'),
    ]
    reply, _ = _ask(OPENAI, (200, openai_response("completed", output), {}))

    first, second, third = reply.message.tool_calls
    assert reply.finish_reason == "tool_calls"
    assert (first.id, first.arguments) == ("a", {})
    assert first.error and second.error
    assert third == ToolCall("c", "search", {"query": "login"})


def test_openai_blocked_and_failed_replies() -> None:
    filtered = openai_response(
        "incomplete", [], incomplete_details={"reason": "content_filter"}
    )
    policy = openai_response("failed", [], error={"code": "bio_policy", "message": "no"})
    broken = openai_response("failed", [], error={"code": "server_error", "message": "no"})
    limited = openai_response(
        "failed", [], error={"code": "rate_limit_exceeded", "message": "no"}
    )

    assert _ask(OPENAI, (200, filtered, {}))[0].finish_reason == "blocked"
    assert _ask(OPENAI, (200, policy, {}))[0].finish_reason == "blocked"
    rejected = (400, OPENAI.error_body("invalid_prompt"), {})
    assert _ask(OPENAI, rejected)[0].finish_reason == "blocked"
    assert type(_failure(OPENAI, (200, broken, {}))) is LLMUnavailable
    assert type(_failure(OPENAI, (200, limited, {}))) is LLMRateLimited


def test_openai_out_of_credit_is_not_a_daily_limit() -> None:
    error = _failure(OPENAI, (429, OPENAI.error_body("insufficient_quota"), {}))

    assert isinstance(error, LLMQuotaExhausted)
    assert not error.daily


@pytest.mark.parametrize(
    ("stop_reason", "expected"),
    [
        ("stop_sequence", "stop"),
        ("model_context_window_exceeded", "truncated"),
        ("pause_turn", "truncated"),
        ("schema_enforcement_failed", "malformed"),
        ("a_reason_added_later", "malformed"),
    ],
)
def test_anthropic_stop_reasons(stop_reason: str, expected: str) -> None:
    message = anthropic_message(stop_reason, [{"type": "text", "text": "Hi"}])

    assert _ask(ANTHROPIC, (200, message, {}))[0].finish_reason == expected
