"""Provider-neutral chat types and errors. Only the adapters know a provider's format."""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal, Protocol

REQUEST_TIMEOUT_SECONDS = 120

_SAFE_CODE = re.compile(r"[\w.-]{1,64}")


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    """JSON Schema for the arguments object."""


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    error: str | None = None
    """Set when the arguments were not a JSON object. Answer the call with a failed result."""


@dataclass(frozen=True, slots=True)
class ToolResult:
    call_id: str
    name: str
    content: str
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class UserMessage:
    text: str


@dataclass(frozen=True, slots=True)
class AssistantMessage:
    provider: str
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    raw: list[dict[str, Any]] = field(default_factory=list)
    """The provider's own output as plain JSON. It is sent back unchanged, because it carries
    reasoning data that the provider checks on the next request."""


@dataclass(frozen=True, slots=True)
class ToolResultsMessage:
    """Every result for one assistant turn. Providers reject a turn answered in parts."""

    results: tuple[ToolResult, ...]
    note: str = ""
    """Our own words to the model, sent after the results. Results hold untrusted text."""


Message = UserMessage | AssistantMessage | ToolResultsMessage


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int = 0
    """The whole prompt, including cached tokens."""
    output_tokens: int = 0
    """Everything generated, including reasoning tokens."""
    reasoning_tokens: int = 0
    cached_tokens: int = 0


FinishReason = Literal["stop", "tool_calls", "truncated", "blocked", "malformed"]


@dataclass(frozen=True, slots=True)
class ModelReply:
    message: AssistantMessage
    usage: Usage
    finish_reason: FinishReason
    attempts: int = 1
    """How many requests this reply took, counting retries."""


class ChatModel(Protocol):
    provider: str
    model: str

    async def complete(
        self, system: str, messages: Sequence[Message], tools: Sequence[Tool]
    ) -> ModelReply: ...


class ModelAdapter(ChatModel, Protocol):
    """What each provider module implements. `complete` makes exactly one attempt."""

    async def check(self) -> None:
        """Read the model's metadata. Must not generate text."""

    async def close(self) -> None: ...


class LLMError(Exception):
    """Holds only the provider, HTTP status and error code.

    Provider messages can quote the prompt, so they are never kept or logged.
    """

    retryable = False

    def __init__(
        self,
        provider: str,
        *,
        status: int | None = None,
        code: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        self.provider = provider
        self.status = status
        self.code = code if code and _SAFE_CODE.fullmatch(code) else None
        self.retry_after = retry_after
        super().__init__(f"provider={provider} status={status} code={self.code}")


class LLMAuthError(LLMError):
    """The key is wrong or may not use this model."""


class LLMBadRequest(LLMError):
    """The provider rejected the request. Sending it again will not help."""


class LLMTimeout(LLMError):
    """No reply in time. Not retried, because the request may already have been charged."""


class LLMRateLimited(LLMError):
    """Too many requests for now."""

    retryable = True


class LLMUnavailable(LLMError):
    """The provider failed or could not be reached."""

    retryable = True


class LLMQuotaExhausted(LLMError):
    """The account or our own daily limit is used up."""

    def __init__(self, provider: str, *, daily: bool = False, **details: Any) -> None:
        super().__init__(provider, **details)
        self.daily = daily


class LLMUsageUnavailable(LLMError):
    """The daily count could not be updated, so the request was not sent."""


def error_from_status(
    provider: str, status: int, code: str | None, retry_after: float | None
) -> LLMError:
    details = {"status": status, "code": code, "retry_after": retry_after}
    if status in (401, 403):
        return LLMAuthError(provider, **details)
    if status == 402:
        return LLMQuotaExhausted(provider, **details)
    if status in (408, 504):
        return LLMTimeout(provider, **details)
    if status == 429:
        return LLMRateLimited(provider, **details)
    if status >= 500 and status != 501:
        return LLMUnavailable(provider, **details)
    return LLMBadRequest(provider, **details)


def carried_text(message: AssistantMessage, provider: str) -> str:
    """Text of a turn that has no raw output for this provider."""
    if message.tool_calls:
        raise LLMBadRequest(provider, code="tool_calls_from_another_provider")
    return message.text


def read_arguments(value: object) -> tuple[dict[str, Any], str | None]:
    """Tool arguments as an object, or an error the model can act on."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}, "The arguments were not valid JSON."
    if not isinstance(value, dict):
        return {}, "The arguments must be a JSON object."
    return value, None


def retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    value = headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())
