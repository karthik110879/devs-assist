"""The investigation loop: the model asks for tools until it answers or a budget runs out."""

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.connectors.llm.base import (
    ChatModel,
    LLMAuthError,
    LLMBadRequest,
    LLMError,
    LLMQuotaExhausted,
    LLMRateLimited,
    LLMTimeout,
    LLMUnavailable,
    LLMUsageUnavailable,
    Message,
    ModelReply,
    ToolCall,
    ToolResult,
    ToolResultsMessage,
    UserMessage,
)
from app.engine.agent import prompts
from app.engine.agent.answer import (
    ASK_USER,
    SUBMIT_ANSWER,
    Clarification,
    Draft,
    StopReason,
    read_answer,
    read_questions,
    text_draft,
)
from app.engine.agent.arguments import ToolInputError
from app.engine.agent.context import SeedError, build_restart, build_seed, estimate_tokens
from app.engine.agent.tools import Toolbox, ToolOutcome

logger = logging.getLogger(__name__)

CALLS_PER_TURN = 8
# Below this many requests, the seed also carries source, so simple questions finish quickly.
SMALL_BUDGET_REQUESTS = 6
MAX_FINAL_SECONDS = 60.0
FINAL_REQUESTS = 2
STUCK_TURNS = 3
# Room for one round: the reply and the tool results it brings.
ROUND_TOKENS = 8_000
NOTES_AT = 0.7

_FAILURES: tuple[tuple[type[LLMError], str], ...] = (
    (LLMAuthError, "The LLM provider rejected the API key or the model"),
    (LLMBadRequest, "The LLM provider rejected the request"),
    (LLMTimeout, "The LLM provider did not reply in time"),
    (LLMRateLimited, "The LLM provider is limiting requests. Try again in a few minutes"),
    (LLMUnavailable, "The LLM provider is unavailable. Try again later"),
    (LLMUsageUnavailable, "The daily LLM request count could not be updated in Postgres"),
)


class InvestigationFailed(Exception):
    """No answer is possible. The message is safe to show to the user."""


@dataclass(frozen=True)
class Budget:
    """Limits for one query. The defaults fit the Gemini free tier."""

    requests: int = 5
    tool_calls: int = 20
    seconds: float = 180.0
    tokens: int = 400_000
    """Input and output of every request together."""
    context_tokens: int = 100_000
    """The size of one prompt."""


@dataclass(frozen=True)
class Step:
    tool: str
    summary: str
    duration_ms: int


@dataclass
class RunUsage:
    turns: int = 0
    """Model requests, counting retries."""
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class _Next:
    """What to tell the model in the next request."""

    results: tuple[ToolResult, ...] = ()
    remarks: tuple[str, ...] = ()


@dataclass
class _Limits:
    """Moments on the event loop's clock, and the limit that ended the research, if any."""

    research_until: float
    answer_by: float
    reached: str | None = None
    final_requests: int = 0
    stuck_turns: int = 0


@dataclass
class _History:
    messages: list[Message] = field(default_factory=list)
    tokens: int = 0
    notes_requested: bool = False


class Investigation:
    """One question. `steps`, `usage`, and the toolbox stay readable after a failure or cancel."""

    def __init__(
        self,
        question: str,
        toolbox: Toolbox,
        model: ChatModel,
        *,
        budget: Budget | None = None,
        focus_paths: Sequence[str] = (),
        allow_clarification: bool = True,
        on_step: Callable[[Step], None] | None = None,
    ) -> None:
        self.steps: list[Step] = []
        self.usage = RunUsage()
        self.toolbox = toolbox
        self._question = question
        self._model = model
        self._budget = budget or Budget()
        self._focus_paths = focus_paths
        self._on_step = on_step
        self._can_ask = allow_clarification
        # These two never change during a run. Providers check that earlier reasoning still
        # belongs to the same prompt and tools, and reject the request if it does not.
        self._system = prompts.system_prompt(allow_clarification)
        self._tools = (
            *toolbox.definitions,
            SUBMIT_ANSWER,
            *([ASK_USER] if allow_clarification else []),
        )
        self._fixed_tokens = estimate_tokens(self._system, *map(str, self._tools))
        self._history = _History(tokens=self._fixed_tokens)
        self._limits = _Limits(0.0, 0.0)
        self._asked_to_submit = False

    async def run(self) -> Draft | Clarification:
        """Investigate once. Raises InvestigationFailed, or CancelledError when cancelled."""
        seconds = self._budget.seconds
        answer_by = _now() + seconds
        self._limits = _Limits(answer_by - min(seconds / 3, MAX_FINAL_SECONDS), answer_by)
        ending = await self._investigate()
        logger.info(
            "Investigation ended: %s after %d requests, %d tool calls, %d tokens",
            ending.stop_reason,
            self.usage.turns,
            self.usage.tool_calls,
            self._tokens_used,
        )
        return ending

    async def _investigate(self) -> Draft | Clarification:
        try:
            seed = await build_seed(
                self._run_tool,
                self.toolbox,
                self._question,
                self._focus_paths,
                include_source=self._budget.requests <= SMALL_BUDGET_REQUESTS,
            )
        except SeedError:
            raise InvestigationFailed("The repository could not be read. Try again later") from None

        following = _Next(remarks=(seed,))
        while True:
            self._prepare_request(following)
            is_final = self._limits.reached is not None
            reply = await self._ask()
            if reply is None:
                if is_final:
                    return self._draft_from_notes()
                following = _Next(remarks=(prompts.REQUEST_STOPPED,))
                continue
            handled = await self._handle(reply)
            if not isinstance(handled, _Next):
                return handled
            if is_final and self._is_spent():
                return self._draft_from_invalid_call(reply) or self._draft_from_notes()
            following = handled

    # --- Requests ---

    def _prepare_request(self, following: _Next) -> None:
        """Add the next message, with our notes after any tool results."""
        history, limits, budget = self._history, self._limits, self._budget
        results, remarks = following.results, list(following.remarks)
        size = history.tokens + _size(results, remarks)
        if results and size > budget.context_tokens:
            restart = build_restart(
                self.toolbox, self._question, results, budget.context_tokens // 2
            )
            self.toolbox.forget_results()
            history = self._history = _History()
            results, remarks = (), [restart, *remarks]
            size = self._fixed_tokens + _size(results, remarks)

        limits.reached = limits.reached or self._limit_reached(size)
        if limits.reached is not None:
            limits.final_requests += 1
            remarks.append(prompts.final_note(limits.reached))
        else:
            if size > budget.context_tokens * NOTES_AT and not history.notes_requested:
                history.notes_requested = True
                remarks.append(prompts.SAVE_NOTES)
            remarks.append(
                prompts.budget_note(
                    budget.requests - self.usage.turns, budget.tool_calls - self.usage.tool_calls
                )
            )
        text = "\n\n".join(remarks)
        history.messages.append(ToolResultsMessage(results, text) if results else UserMessage(text))
        history.tokens = size

    def _limit_reached(self, prompt_tokens: int) -> str | None:
        """Say why the next request must be the final one, or None if research can go on."""
        budget = self._budget
        if budget.requests - self.usage.turns <= 1:
            return "the request limit is reached"
        if self.usage.tool_calls >= budget.tool_calls:
            return "the tool call limit is reached"
        if _now() >= self._limits.research_until:
            return "the time limit is reached"
        # One more round and the final request must both fit.
        if self._tokens_used + 2 * (prompt_tokens + ROUND_TOKENS) > budget.tokens:
            return "the token limit is reached"
        if self._limits.stuck_turns >= STUCK_TURNS:
            return "the last turns found nothing new"
        return None

    async def _ask(self) -> ModelReply | None:
        """Send the history. None means that time ran out first."""
        limits = self._limits
        deadline = limits.research_until if limits.reached is None else limits.answer_by
        if _now() >= deadline:
            return None
        self.usage.turns += 1
        scope = asyncio.timeout_at(deadline)
        try:
            async with scope:
                reply = await self._model.complete(
                    self._system, tuple(self._history.messages), self._tools
                )
        except LLMError as error:
            raise InvestigationFailed(_failure_message(error)) from error
        except TimeoutError:
            if not scope.expired():
                raise
            return None
        self.usage.turns += reply.attempts - 1
        self.usage.input_tokens += reply.usage.input_tokens
        self.usage.output_tokens += reply.usage.output_tokens
        # The provider's own count replaces our estimate.
        self._history.tokens = reply.usage.input_tokens or self._history.tokens
        if reply.finish_reason == "blocked":
            raise InvestigationFailed("The LLM provider declined to answer this question")
        return reply

    def _is_spent(self) -> bool:
        """Whether the final request can no longer be repeated."""
        return (
            self._limits.final_requests >= FINAL_REQUESTS
            or self.usage.turns >= self._budget.requests
            or _now() >= self._limits.answer_by
        )

    @property
    def _tokens_used(self) -> int:
        return self.usage.input_tokens + self.usage.output_tokens

    @property
    def _stop_reason(self) -> StopReason:
        return "answered" if self._limits.reached is None else "budget_exhausted"

    # --- Replies ---

    async def _handle(self, reply: ModelReply) -> Draft | Clarification | _Next:
        message, is_final = reply.message, self._limits.reached is not None
        text = message.text.strip()
        is_cut = reply.finish_reason == "truncated"
        if is_cut and is_final and text and not message.tool_calls:
            limitation = "The answer was cut off at the length limit."
            return text_draft(text, self._stop_reason, [limitation])
        if is_cut:
            return _Next(remarks=(prompts.REPLY_CUT_OFF,))
        if reply.finish_reason == "malformed" or not (message.tool_calls or text):
            return _Next(remarks=(prompts.REPLY_UNREADABLE,))

        self._history.messages.append(message)
        self._history.tokens += reply.usage.output_tokens or estimate_tokens(text)
        if message.tool_calls:
            return await self._handle_calls(message.tool_calls)
        if is_final or self._asked_to_submit:
            return text_draft(text, self._stop_reason)
        self._asked_to_submit = True
        return _Next(remarks=(prompts.ASK_FOR_SUBMISSION,))

    async def _handle_calls(self, calls: Sequence[ToolCall]) -> Draft | Clarification | _Next:
        """A valid finishing call wins. Otherwise run the calls and answer them in order."""
        refused: dict[int, str] = {}
        for position, call in enumerate(calls):
            try:
                if call.name == SUBMIT_ANSWER.name:
                    return read_answer(call, self._stop_reason)
                if call.name == ASK_USER.name and self._can_ask:
                    return read_questions(call)
            except ToolInputError as error:
                refused[position] = str(error)

        research = 0
        for position, call in enumerate(calls):
            if position in refused or call.name == "update_notes":
                continue
            if self._limits.reached is not None:
                refused[position] = prompts.FINISH_FIRST
            elif research >= CALLS_PER_TURN:
                refused[position] = f"Not run: one turn may have {CALLS_PER_TURN} calls. Ask again."
            elif self.usage.tool_calls >= self._budget.tool_calls:
                refused[position] = "Not run: all tool calls are used."
            else:
                research += 1
                self.usage.tool_calls += 1

        allowed = {i: call for i, call in enumerate(calls) if i not in refused}
        outcomes = await self._run_together(allowed)
        results = []
        for position, call in enumerate(calls):
            if position in outcomes:
                results.append(outcomes[position].result)
            else:
                problem = refused.get(position, "Stopped, because the research time ran out.")
                results.append(ToolResult(call.id, call.name, problem, is_error=True))

        if not outcomes:
            # Only refused calls or an invalid submission. Their errors already say what to do.
            return _Next(tuple(results))
        if any(not (item.repeated or item.result.is_error) for item in outcomes.values()):
            self._limits.stuck_turns = 0
            return _Next(tuple(results))
        self._limits.stuck_turns += 1
        return _Next(tuple(results), (prompts.NO_PROGRESS,))

    async def _run_together(self, calls: dict[int, ToolCall]) -> dict[int, ToolOutcome]:
        """Run the calls at once. Calls still running when research time ends are left out."""
        if not calls:
            return {}
        tasks = {
            position: asyncio.create_task(self._run_call(call)) for position, call in calls.items()
        }
        limits = self._limits
        deadline = limits.research_until if limits.reached is None else limits.answer_by
        try:
            await asyncio.wait(tasks.values(), timeout=max(0.0, deadline - _now()))
        finally:
            # This also runs when the investigation itself is cancelled.
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
        return {position: task.result() for position, task in tasks.items() if not task.cancelled()}

    async def _run_tool(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        return await self._run_call(ToolCall("seed", name, arguments))

    async def _run_call(self, call: ToolCall) -> ToolOutcome:
        started = _now()
        outcome = await self.toolbox.run(call)
        step = Step(outcome.result.name, outcome.summary, round((_now() - started) * 1000))
        self.steps.append(step)
        if self._on_step is not None:
            self._on_step(step)
        return outcome

    # --- Endings without a valid submission ---

    def _draft_from_invalid_call(self, reply: ModelReply) -> Draft | None:
        """Keep the text of a last submission that only had the wrong shape."""
        for call in reply.message.tool_calls:
            text = call.arguments.get("answer") if call.name == SUBMIT_ANSWER.name else None
            if isinstance(text, str) and text.strip():
                return text_draft(text, self._stop_reason)
        return None

    def _draft_from_notes(self) -> Draft:
        notes = self.toolbox.notes
        lines = [f"- {finding}" for finding in notes.findings]
        text = "\n".join(
            ["The investigation ended before an answer was written. Findings so far:", *lines]
            if lines
            else [
                "The investigation ended before an answer was written, and no findings were saved."
            ]
        )
        reason = f"No complete answer: {self._limits.reached}."
        return text_draft(text, self._stop_reason, [reason, *notes.todo])


def _now() -> float:
    return asyncio.get_running_loop().time()


def _size(results: Sequence[ToolResult], remarks: Sequence[str]) -> int:
    return estimate_tokens(*(result.content for result in results), *remarks)


def _failure_message(error: LLMError) -> str:
    if isinstance(error, LLMQuotaExhausted):
        if error.daily:
            return "The daily LLM quota is used up. Try again tomorrow or use another model"
        return "The LLM account is out of credit or quota"
    for kind, message in _FAILURES:
        if isinstance(error, kind):
            return message
    return "The LLM request failed"
