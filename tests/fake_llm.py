"""A scripted ChatModel, for testing code that talks to a model."""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from app.connectors.llm.base import (
    AssistantMessage,
    LLMError,
    Message,
    ModelReply,
    Tool,
    ToolCall,
    Usage,
)

USAGE = Usage(input_tokens=10, output_tokens=5)


class FakeChatModel:
    """Returns the scripted replies in order, raising any that are errors.

    A step can also be an async function, which is awaited for its reply.

    `requests` keeps what each call was given, so tests can check the conversation.
    """

    def __init__(
        self,
        *script: ModelReply | LLMError | Callable[[], Awaitable[ModelReply]],
        provider: str = "fake",
        model: str = "fake-model",
        check_error: LLMError | None = None,
    ) -> None:
        self.provider = provider
        self.model = model
        self.requests: list[tuple[str, list[Message], list[Tool]]] = []
        self.checks = 0
        self.closed = False
        self.check_error = check_error
        self._script = list(script)

    async def complete(
        self, system: str, messages: Sequence[Message], tools: Sequence[Tool]
    ) -> ModelReply:
        self.requests.append((system, list(messages), list(tools)))
        if not self._script:
            raise AssertionError("The scripted model has no replies left")
        step = self._script.pop(0)
        if isinstance(step, LLMError):
            raise step
        return step if isinstance(step, ModelReply) else await step()

    async def check(self) -> None:
        self.checks += 1
        if self.check_error is not None:
            raise self.check_error

    async def close(self) -> None:
        self.closed = True


def text_reply(text: str) -> ModelReply:
    message = AssistantMessage("fake", text, raw=[{"text": text}])
    return ModelReply(message, USAGE, "stop")


def tool_reply(*calls: tuple[str, dict[str, Any]]) -> ModelReply:
    """A turn that calls tools, as (name, arguments) pairs. Ids are call-1, call-2, ..."""
    tool_calls = tuple(
        ToolCall(f"call-{number}", name, arguments)
        for number, (name, arguments) in enumerate(calls, start=1)
    )
    message = AssistantMessage("fake", tool_calls=tool_calls, raw=[{"calls": len(calls)}])
    return ModelReply(message, USAGE, "tool_calls")
