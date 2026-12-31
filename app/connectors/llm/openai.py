"""OpenAI through the Responses API."""

from collections.abc import Sequence
from typing import Any

import httpx2
import openai

from app.connectors.llm.base import (
    REQUEST_TIMEOUT_SECONDS,
    AssistantMessage,
    FinishReason,
    LLMError,
    LLMQuotaExhausted,
    LLMTimeout,
    LLMUnavailable,
    Message,
    ModelReply,
    Tool,
    ToolCall,
    ToolResultsMessage,
    Usage,
    UserMessage,
    carried_text,
    error_from_status,
    read_arguments,
    retry_after_seconds,
)

_BASE_URL = "https://api.openai.com/v1"

_BLOCKED_CODES = {
    "invalid_prompt",
    "content_filter",
    "content_policy_violation",
    "bio_policy",
    "misalignment_policy_violation",
}


class OpenAIModel:
    provider = "openai"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        effort: str | None = None,
        max_output_tokens: int | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self.model = model
        self._effort = effort
        self._max_output_tokens = max_output_tokens
        # Without an explicit URL the SDK reads one from the environment.
        self._client = openai.AsyncOpenAI(
            api_key=api_key,
            base_url=_BASE_URL,
            max_retries=0,
            timeout=REQUEST_TIMEOUT_SECONDS,
            http_client=httpx2.AsyncClient(transport=transport) if transport else None,
        )

    async def complete(
        self, system: str, messages: Sequence[Message], tools: Sequence[Tool]
    ) -> ModelReply:
        request: dict[str, Any] = {
            "model": self.model,
            "input": self._input(messages),
            "store": False,
            # Nothing is stored, so reasoning must come back in a form we can replay.
            "include": ["reasoning.encrypted_content"],
        }
        if system:
            request["instructions"] = system
        if tools:
            request["tools"] = [
                {
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                    # Strict mode makes every field required, and our tools have optional ones.
                    "strict": False,
                }
                for tool in tools
            ]
        if self._effort:
            request["reasoning"] = {"effort": self._effort}
        if self._max_output_tokens:
            request["max_output_tokens"] = self._max_output_tokens

        try:
            response = await self._client.responses.create(**request)
        except Exception as error:
            failure = self._translate(error)
            if failure.code not in _BLOCKED_CODES:
                raise failure from None
            return ModelReply(AssistantMessage(self.provider), Usage(), "blocked")
        return self._reply(response)

    async def check(self) -> None:
        try:
            await self._client.models.retrieve(self.model)
        except Exception as error:
            raise self._translate(error) from None

    async def close(self) -> None:
        await self._client.close()

    def _input(self, messages: Sequence[Message]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for message in messages:
            if isinstance(message, UserMessage):
                items.append({"role": "user", "content": message.text})
            elif isinstance(message, ToolResultsMessage):
                # This API has no error flag, so a failure is marked in the text.
                items.extend(
                    {
                        "type": "function_call_output",
                        "call_id": result.call_id,
                        "output": f"Error: {result.content}" if result.is_error else result.content,
                    }
                    for result in message.results
                )
                if message.note:
                    items.append({"role": "user", "content": message.note})
            elif message.provider == self.provider and message.raw:
                items.extend(message.raw)
            elif text := carried_text(message, self.provider):
                items.append({"role": "assistant", "content": text})
        return items

    def _reply(self, response: Any) -> ModelReply:
        raw = [
            item.model_dump(mode="json", by_alias=True, exclude_none=True)
            for item in response.output
        ]
        parts = [
            part
            for item in raw
            if item.get("type") == "message"
            for part in item.get("content", [])
        ]
        refused = any(part.get("type") == "refusal" for part in parts)
        calls = []
        for item in raw:
            if item.get("type") == "function_call":
                arguments, problem = read_arguments(item.get("arguments"))
                calls.append(ToolCall(item["call_id"], item["name"], arguments, problem))
        return ModelReply(
            message=AssistantMessage(
                provider=self.provider,
                text="".join(part.get("text") or part.get("refusal") or "" for part in parts),
                tool_calls=tuple(calls),
                raw=raw,
            ),
            usage=_usage(response.usage),
            finish_reason=self._finish_reason(response, refused=refused, has_calls=bool(calls)),
        )

    def _finish_reason(self, response: Any, *, refused: bool, has_calls: bool) -> FinishReason:
        if response.status == "incomplete":
            details = response.incomplete_details
            is_blocked = details is not None and details.reason == "content_filter"
            return "blocked" if is_blocked else "truncated"
        if response.status not in ("completed", None):
            code = response.error.code if response.error else f"reply_{response.status}"
            if code in _BLOCKED_CODES:
                return "blocked"
            raise self._error(429 if code == "rate_limit_exceeded" else 500, code, None)
        if refused:
            return "blocked"
        return "tool_calls" if has_calls else "stop"

    def _translate(self, error: Exception) -> LLMError:
        if isinstance(error, openai.APIStatusError):
            retry_after = retry_after_seconds(error.response.headers)
            return self._error(error.status_code, error.code, retry_after)
        if isinstance(error, openai.APITimeoutError):
            return LLMTimeout(self.provider, code="timeout")
        if isinstance(error, openai.APIConnectionError):
            return LLMUnavailable(self.provider, code="connection_failed")
        return LLMError(self.provider, code=type(error).__name__)

    def _error(self, status: int, code: str | None, retry_after: float | None) -> LLMError:
        if code == "insufficient_quota":
            # Out of credit, which does not reset at midnight like a daily limit.
            return LLMQuotaExhausted(self.provider, status=status, code=code)
        return error_from_status(self.provider, status, code, retry_after)


def _usage(usage: Any) -> Usage:
    if usage is None:
        return Usage()
    cached = usage.input_tokens_details
    reasoning = usage.output_tokens_details
    return Usage(
        input_tokens=usage.input_tokens or 0,
        output_tokens=usage.output_tokens or 0,
        reasoning_tokens=(reasoning.reasoning_tokens or 0) if reasoning else 0,
        cached_tokens=(cached.cached_tokens or 0) if cached else 0,
    )
