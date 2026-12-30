"""Sample provider responses for the adapter contract tests.

These are written by hand from the SDK types and published docs. They are not recordings. The one
exception is GEMINI_BAD_KEY, which has the shape Gemini returned for a made-up key.
"""

import json
from dataclasses import dataclass
from typing import Any

import httpx
import httpx2

API_KEY = "sample-key-123"
MODEL = "sample-model"

GEMINI_BAD_KEY = [
    {
        "error": {
            "code": 400,
            "message": "API key not valid. Please pass a valid API key.",
            "status": "INVALID_ARGUMENT",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                    "reason": "API_KEY_INVALID",
                    "domain": "googleapis.com",
                }
            ],
        }
    }
]


class FakeNetwork:
    """Answers each request with the next (status, body, headers), or raises an exception."""

    def __init__(self, *answers: Any) -> None:
        self.requests: list[Any] = []
        self._answers = list(answers)

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]

    def transport(self, library: Any) -> Any:
        def handle(request: Any) -> Any:
            self.requests.append(request)
            answer = self._answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            status, body, headers = answer
            return library.Response(status, json=body, headers=headers)

        return library.MockTransport(handle)


@dataclass(frozen=True)
class ProviderSample:
    """The same situations, in one provider's format."""

    name: str
    library: Any
    host: str
    text: dict[str, Any]
    tool_calls: dict[str, Any]
    tool_calls_output: list[dict[str, Any]]
    truncated: dict[str, Any]
    blocked: dict[str, Any]
    metadata: dict[str, Any]

    def adapter(self, network: FakeNetwork, **options: Any) -> Any:
        return self._adapter_class()(
            api_key=API_KEY, model=MODEL, transport=network.transport(self.library), **options
        )

    def _adapter_class(self) -> Any:
        if self.name == "gemini":
            from app.connectors.llm.gemini import GeminiModel

            return GeminiModel
        if self.name == "openai":
            from app.connectors.llm.openai import OpenAIModel

            return OpenAIModel
        from app.connectors.llm.anthropic import AnthropicModel

        return AnthropicModel

    def error_body(self, code: str, message: str = "provider message") -> dict[str, Any]:
        if self.name == "anthropic":
            return {"type": "error", "error": {"type": code, "message": message}}
        return {"error": {"code": code, "message": message}}

    def replayed(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        """The assistant turn in a request made of user text, that turn, and two results."""
        if self.name == "anthropic":
            return body["messages"][1]["content"]
        return body["input"][1:-2]

    def results(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        if self.name == "anthropic":
            assert len(body["messages"]) == 3
            return body["messages"][2]["content"]
        return body["input"][-2:]


def gemini_interaction(status: str, steps: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
        "id": "int-1",
        "object": "interaction",
        "model": MODEL,
        "status": status,
        "steps": steps,
        "usage": {
            "total_input_tokens": 100,
            "total_output_tokens": 20,
            "total_thought_tokens": 30,
            "total_cached_tokens": 40,
            "total_tokens": 150,
        },
        **extra,
    }


def openai_response(status: str, output: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 1,
        "model": MODEL,
        "status": status,
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": {
            "input_tokens": 100,
            "input_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 0},
            "output_tokens": 50,
            "output_tokens_details": {"reasoning_tokens": 30},
            "total_tokens": 150,
        },
        **extra,
    }


def anthropic_message(stop_reason: str, content: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 50,
            "cache_creation_input_tokens": 10,
            "cache_read_input_tokens": 40,
            "output_tokens": 50,
            "output_tokens_details": {"thinking_tokens": 30},
        },
    }


def gemini_text(text: str) -> dict[str, Any]:
    return {"type": "model_output", "content": [{"type": "text", "text": text}]}


def openai_text(text: str) -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def openai_call(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    return {
        "id": f"fc_{call_id}",
        "type": "function_call",
        "call_id": call_id,
        "name": name,
        "arguments": arguments,
        "status": "completed",
    }


_GEMINI_CALLS = [
    {"type": "thought", "signature": "c2lnbmF0dXJl", "summary": []},
    {
        "type": "function_call",
        "id": "a",
        "name": "search",
        "arguments": {"query": "login"},
        "signature": "Y2FsbC1zaWduYXR1cmU=",
        "field_added_later": {"kept": True},
    },
    {"type": "function_call", "id": "b", "name": "read", "arguments": {"path": "a.rb"}},
]
_OPENAI_CALLS = [
    {
        "id": "rs_1",
        "type": "reasoning",
        "summary": [],
        "encrypted_content": "encrypted-reasoning",
    },
    {
        **openai_call("a", "search", '{"query": "login"}'),
        "async": False,
        "field_added_later": {"kept": True},
    },
    openai_call("b", "read", '{"path": "a.rb"}'),
]
_ANTHROPIC_CALLS = [
    {"type": "thinking", "thinking": "Look for it", "signature": "thinking-signature"},
    {"type": "redacted_thinking", "data": "redacted-data"},
    {
        "type": "tool_use",
        "id": "a",
        "name": "search",
        "input": {"query": "login"},
        "field_added_later": {"kept": True},
    },
    {"type": "tool_use", "id": "b", "name": "read", "input": {"path": "a.rb"}},
]

GEMINI = ProviderSample(
    name="gemini",
    library=httpx,
    host="generativelanguage.googleapis.com",
    text=gemini_interaction("completed", [gemini_text("Hello")]),
    tool_calls=gemini_interaction("requires_action", _GEMINI_CALLS),
    tool_calls_output=_GEMINI_CALLS,
    truncated=gemini_interaction("incomplete", [gemini_text("Hel")]),
    blocked=gemini_interaction("failed", [], errors=[{"code": "safety", "message": "no"}]),
    metadata={"name": f"models/{MODEL}"},
)
OPENAI = ProviderSample(
    name="openai",
    library=httpx2,
    host="api.openai.com",
    text=openai_response("completed", [openai_text("Hello")]),
    tool_calls=openai_response("completed", _OPENAI_CALLS),
    tool_calls_output=_OPENAI_CALLS,
    truncated=openai_response(
        "incomplete",
        [openai_text("Hel")],
        incomplete_details={"reason": "max_output_tokens"},
    ),
    blocked=openai_response(
        "completed",
        [{**openai_text(""), "content": [{"type": "refusal", "refusal": "I cannot help."}]}],
    ),
    metadata={"id": MODEL, "object": "model", "created": 1, "owned_by": "openai"},
)
ANTHROPIC = ProviderSample(
    name="anthropic",
    library=httpx2,
    host="api.anthropic.com",
    text=anthropic_message("end_turn", [{"type": "text", "text": "Hello"}]),
    tool_calls=anthropic_message("tool_use", _ANTHROPIC_CALLS),
    tool_calls_output=_ANTHROPIC_CALLS,
    truncated=anthropic_message("max_tokens", [{"type": "text", "text": "Hel"}]),
    blocked=anthropic_message("refusal", []),
    metadata={
        "id": MODEL,
        "type": "model",
        "display_name": "Sample",
        "created_at": "2026-01-01T00:00:00Z",
    },
)

PROVIDERS = (GEMINI, OPENAI, ANTHROPIC)
