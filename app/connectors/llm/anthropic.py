"""Anthropic through the Messages API."""

from collections.abc import Sequence
from typing import Any

import anthropic
import httpx2

from app.connectors.llm.base import (
    REQUEST_TIMEOUT_SECONDS,
    AssistantMessage,
    FinishReason,
    LLMError,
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

_BASE_URL = "https://api.anthropic.com"

# The API requires a limit. This one counts thinking as well as the answer.
_DEFAULT_MAX_TOKENS = 16_000

_FINISH_REASONS: dict[str, FinishReason] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "truncated",
    "model_context_window_exceeded": "truncated",
    "pause_turn": "truncated",
    "refusal": "blocked",
    "schema_enforcement_failed": "malformed",
}


class AnthropicModel:
    provider = "anthropic"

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
        self._max_tokens = max_output_tokens or _DEFAULT_MAX_TOKENS
        # Without an explicit URL the SDK reads one from the environment.
        self._client = anthropic.AsyncAnthropic(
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
            "max_tokens": self._max_tokens,
            "messages": self._messages(messages),
        }
        if system:
            request["system"] = system
        if tools:
            request["tools"] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.parameters,
                }
                for tool in tools
            ]
        if self._effort:
            request["output_config"] = {"effort": self._effort}

        try:
            response = await self._client.messages.create(**request)
        except Exception as error:
            raise self._translate(error) from None
        return self._reply(response)

    async def check(self) -> None:
        try:
            await self._client.models.retrieve(self.model)
        except Exception as error:
            raise self._translate(error) from None

    async def close(self) -> None:
        await self._client.close()

    def _messages(self, messages: Sequence[Message]) -> list[dict[str, Any]]:
        turns: list[dict[str, Any]] = []
        for message in messages:
            if isinstance(message, UserMessage):
                turns.append({"role": "user", "content": message.text})
            elif isinstance(message, ToolResultsMessage):
                results = [
                    {
                        "type": "tool_result",
                        "tool_use_id": result.call_id,
                        "content": result.content,
                        "is_error": result.is_error,
                    }
                    for result in message.results
                ]
                # Text is only allowed after the results, and in the same message.
                note = [{"type": "text", "text": message.note}] if message.note else []
                turns.append({"role": "user", "content": [*results, *note]})
            elif message.provider == self.provider and message.raw:
                turns.append({"role": "assistant", "content": message.raw})
            elif text := carried_text(message, self.provider):
                turns.append({"role": "assistant", "content": text})
        return turns

    def _reply(self, response: Any) -> ModelReply:
        raw = [
            block.model_dump(mode="json", by_alias=True, exclude_none=True)
            for block in response.content
        ]
        calls = []
        for block in raw:
            if block.get("type") == "tool_use":
                arguments, problem = read_arguments(block.get("input"))
                calls.append(ToolCall(block["id"], block["name"], arguments, problem))
        return ModelReply(
            message=AssistantMessage(
                provider=self.provider,
                text="".join(block["text"] for block in raw if block.get("type") == "text"),
                tool_calls=tuple(calls),
                raw=raw,
            ),
            usage=_usage(response.usage),
            finish_reason=_FINISH_REASONS.get(response.stop_reason, "malformed"),
        )

    def _translate(self, error: Exception) -> LLMError:
        if isinstance(error, anthropic.APIStatusError):
            retry_after = retry_after_seconds(error.response.headers)
            return error_from_status(self.provider, error.status_code, error.type, retry_after)
        if isinstance(error, anthropic.APITimeoutError):
            return LLMTimeout(self.provider, code="timeout")
        if isinstance(error, anthropic.APIConnectionError):
            return LLMUnavailable(self.provider, code="connection_failed")
        return LLMError(self.provider, code=type(error).__name__)


def _usage(usage: Any) -> Usage:
    cached = usage.cache_read_input_tokens or 0
    thinking = usage.output_tokens_details
    return Usage(
        # Anthropic counts cached and newly cached tokens apart from the rest of the prompt.
        input_tokens=usage.input_tokens + cached + (usage.cache_creation_input_tokens or 0),
        output_tokens=usage.output_tokens,
        reasoning_tokens=(thinking.thinking_tokens or 0) if thinking else 0,
        cached_tokens=cached,
    )
