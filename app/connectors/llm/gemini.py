"""Gemini through the Interactions API."""

from collections.abc import Mapping, Sequence
from typing import Any

import httpx
from google import genai
from google.genai import _interactions_errors as interaction_errors
from google.genai import errors, types

from app.connectors.llm.base import (
    REQUEST_TIMEOUT_SECONDS,
    AssistantMessage,
    FinishReason,
    LLMAuthError,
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

_BASE_URL = "https://generativelanguage.googleapis.com"

# These codes describe the reply, not a failed request. Gemini may send them either way.
_OUTCOMES: dict[str, FinishReason] = {
    "safety": "blocked",
    "recitation": "blocked",
    "language": "blocked",
    "prohibited_content": "blocked",
    "spii": "blocked",
    "blocklist": "blocked",
    "content_blocked": "blocked",
    "malformed_function_call": "malformed",
    "malformed_tool_call": "malformed",
    "unexpected_tool_call": "malformed",
    "too_many_tool_calls": "malformed",
}
_RATE_LIMIT_CODES = {"rate_limit_exceeded", "too_many_requests", "quota_exceeded"}
_INPUT_STEPS = {"user_input", "function_result"}


class GeminiModel:
    provider = "gemini"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        effort: str | None = None,
        max_output_tokens: int | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.model = model
        self._generation_config: dict[str, Any] = {}
        if effort:
            self._generation_config["thinking_level"] = effort
        if max_output_tokens:
            self._generation_config["max_output_tokens"] = max_output_tokens
        # The SDK reads its own environment variables for anything left out here, and they can
        # send requests to Google Cloud or another host.
        self._client = genai.Client(
            api_key=api_key,
            vertexai=False,
            http_options=types.HttpOptions(
                base_url=_BASE_URL,
                timeout=REQUEST_TIMEOUT_SECONDS * 1000,
                retry_options=types.HttpRetryOptions(attempts=1),
                async_client_args={"transport": transport} if transport else None,
            ),
        )

    async def complete(
        self, system: str, messages: Sequence[Message], tools: Sequence[Tool]
    ) -> ModelReply:
        request: dict[str, Any] = {
            "model": self.model,
            "input": self._input(messages),
            "store": False,
        }
        if system:
            request["system_instruction"] = system
        if tools:
            request["tools"] = [
                {
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                }
                for tool in tools
            ]
        if self._generation_config:
            request["generation_config"] = self._generation_config

        try:
            interaction = await self._client.aio.interactions.create(**request)
        except Exception as error:
            failure = self._translate(error)
            outcome = _OUTCOMES.get(failure.code or "")
            if outcome is None:
                raise failure from None
            return ModelReply(AssistantMessage(self.provider), Usage(), outcome)
        return self._reply(interaction)

    async def check(self) -> None:
        try:
            await self._client.aio.models.get(model=self.model)
        except Exception as error:
            raise self._translate(error) from None

    async def close(self) -> None:
        await self._client.aio.aclose()

    def _input(self, messages: Sequence[Message]) -> list[dict[str, Any]]:
        steps: list[dict[str, Any]] = []
        for message in messages:
            if isinstance(message, UserMessage):
                steps.append(_text_step("user_input", message.text))
            elif isinstance(message, ToolResultsMessage):
                steps.extend(
                    {
                        "type": "function_result",
                        "call_id": result.call_id,
                        "name": result.name,
                        "result": result.content,
                        "is_error": result.is_error,
                    }
                    for result in message.results
                )
                if message.note:
                    steps.append(_text_step("user_input", message.note))
            elif message.provider == self.provider and message.raw:
                steps.extend(message.raw)
            elif text := carried_text(message, self.provider):
                steps.append(_text_step("model_output", text))
        return steps

    def _reply(self, interaction: Any) -> ModelReply:
        steps = [
            step.model_dump(mode="json", by_alias=True, exclude_none=True)
            for step in interaction.steps or []
        ]
        raw = [step for step in steps if step.get("type") not in _INPUT_STEPS]
        text = "".join(
            part.get("text", "")
            for step in raw
            if step.get("type") == "model_output"
            for part in step.get("content", [])
            if part.get("type") == "text"
        )
        calls = []
        for step in raw:
            if step.get("type") == "function_call":
                arguments, problem = read_arguments(step.get("arguments"))
                calls.append(ToolCall(step["id"], step["name"], arguments, problem))
        return ModelReply(
            message=AssistantMessage(self.provider, text, tuple(calls), raw),
            usage=_usage(interaction.usage),
            finish_reason=self._finish_reason(interaction, raw, has_output=bool(text or calls)),
        )

    def _finish_reason(
        self, interaction: Any, raw: list[dict[str, Any]], *, has_output: bool
    ) -> FinishReason:
        codes = [error.code.lower() for error in interaction.errors or [] if error.code]
        for code in codes:
            if code in _OUTCOMES:
                return _OUTCOMES[code]
        if interaction.status in ("incomplete", "budget_exceeded"):
            return "truncated"
        step_failed = any(step.get("error") for step in raw) and not has_output
        if interaction.status in ("completed", "requires_action") and not step_failed:
            if any(step.get("type") == "function_call" for step in raw):
                return "tool_calls"
            return "stop" if interaction.status == "completed" else "malformed"
        code = codes[0] if codes else f"reply_{interaction.status}"
        raise self._error(429 if code in _RATE_LIMIT_CODES else 500, {"code": code}, {})

    def _translate(self, error: Exception) -> LLMError:
        # Reply calls and metadata calls raise different error families.
        if isinstance(error, interaction_errors.APIStatusError):
            return self._error(error.status_code, _error_body(error.body), error.response.headers)
        if isinstance(error, errors.APIError):
            headers = getattr(error.response, "headers", None) or {}
            return self._error(error.code, _error_body(error.details), headers)
        if isinstance(error, interaction_errors.APITimeoutError | httpx.TimeoutException):
            return LLMTimeout(self.provider, code="timeout")
        if isinstance(error, interaction_errors.APIConnectionError | httpx.TransportError):
            return LLMUnavailable(self.provider, code="connection_failed")
        return LLMError(self.provider, code=type(error).__name__)

    def _error(self, status: int, body: dict[str, Any], headers: Mapping[str, str]) -> LLMError:
        """Read both of Gemini's error formats: a named code, or Google's `details` list."""
        details = [item for item in body.get("details") or [] if isinstance(item, dict)]
        code = body.get("code")
        if not isinstance(code, str):
            reasons = [item["reason"] for item in details if isinstance(item.get("reason"), str)]
            code = reasons[0] if reasons else str(body.get("status") or "")
        code = code.lower()

        if code in ("api_key_invalid", "invalid_api_key"):
            return LLMAuthError(self.provider, status=status, code=code)
        if status == 429 and (code == "quota_exceeded" or _is_daily_quota(details)):
            return LLMQuotaExhausted(self.provider, status=status, code=code, daily=True)
        retry_after = retry_after_seconds(headers)
        if retry_after is None:
            retry_after = _retry_delay(details)
        return error_from_status(self.provider, status, code, retry_after)


def _text_step(kind: str, text: str) -> dict[str, Any]:
    return {"type": kind, "content": [{"type": "text", "text": text}]}


def _usage(usage: Any) -> Usage:
    if usage is None:
        return Usage()
    prompt = usage.total_input_tokens or 0
    output = usage.total_output_tokens or 0
    # The docs do not say whether the output count includes thinking. The total always does.
    generated = (usage.total_tokens or 0) - prompt - (usage.total_tool_use_tokens or 0)
    return Usage(
        input_tokens=prompt,
        output_tokens=max(output, generated),
        reasoning_tokens=usage.total_thought_tokens or 0,
        cached_tokens=usage.total_cached_tokens or 0,
    )


def _error_body(body: object) -> dict[str, Any]:
    if isinstance(body, list):
        body = body[0] if body else None
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, dict) else {}


def _is_daily_quota(details: list[dict[str, Any]]) -> bool:
    return any(
        "PerDay" in str(violation.get("quotaId"))
        for item in details
        for violation in item.get("violations") or []
        if isinstance(violation, dict)
    )


def _retry_delay(details: list[dict[str, Any]]) -> float | None:
    for item in details:
        delay = item.get("retryDelay")
        if isinstance(delay, str):
            try:
                return float(delay.removesuffix("s"))
            except ValueError:
                return None
    return None
