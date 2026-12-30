"""The investigation loop: the model asks for tools until it answers, plans, or runs out."""

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, fields, replace
from typing import Any, Literal, NoReturn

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
    Tool,
    ToolCall,
    ToolResult,
    ToolResultsMessage,
    UserMessage,
)
from app.engine.agent import prompts
from app.engine.agent.answer import (
    ASK_USER,
    SUBMIT_ANSWER,
    Answer,
    Clarification,
    Draft,
    RunUsage,
    StopReason,
    one_lower,
    read_answer,
    read_questions,
    text_draft,
    weaken,
)
from app.engine.agent.arguments import ToolInputError, read_call
from app.engine.agent.citations import ground
from app.engine.agent.context import SeedError, build_restart, build_seed, estimate_tokens
from app.engine.agent.memory import Conversation, Memory
from app.engine.agent.plan import (
    START_PLAN,
    SUBMIT_PLAN,
    StartPlanArguments,
    SubmitPlanArguments,
    submit_plan_tool,
)
from app.engine.agent.plan_checks import CheckedPlan, check_plan
from app.engine.agent.review import (
    SUBMIT_REVIEW,
    Review,
    plan_review_messages,
    read_review,
    review_messages,
)
from app.engine.agent.tools import Toolbox, ToolOutcome

logger = logging.getLogger(__name__)

CALLS_PER_TURN = 8
# Below this many requests, the seed also carries source, so simple questions finish quickly.
SMALL_BUDGET_REQUESTS = 6
MAX_FINAL_SECONDS = 60.0
# A plan with code takes longer to write.
MAX_PLAN_SECONDS = 100.0
FINAL_REQUESTS = 2
STUCK_TURNS = 3
# Room for one round: the reply and the tool results it brings.
ROUND_TOKENS = 8_000
NOTES_AT = 0.7
# An answer that fails the checks this often is repaired in code, to save requests.
MAX_CORRECTIONS = 2
SEARCH_TOOLS = frozenset({"search_code", "grep_code", "find_symbol", "list_files"})
MIN_SEARCH_TOOLS = 2
TIME_LIMIT = "the time limit is reached"
NOT_REVIEWED = "The check against the source code did not finish."
PLAN_UNFINISHED = "The implementation plan was not finished."
REPO_UNREADABLE = "The repository could not be read. Try again later"

Mode = Literal["auto", "answer", "plan"]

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
    review_rounds: int = 0
    """How often a second model call may check the result. It uses the same budget."""


PLAN_BUDGET = Budget(requests=8, tool_calls=30, seconds=300.0, review_rounds=1)


@dataclass(frozen=True)
class Step:
    tool: str
    summary: str
    duration_ms: int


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
    has_guide: bool = False


class Investigation:
    """One question or change request.

    In `auto` mode the model decides whether to plan. The limits then rise to `plan_budget`.
    `memory` is what the last finished turn of the same conversation left behind.
    `steps`, `usage`, and the toolbox stay readable after a failure or cancel.
    """

    def __init__(
        self,
        question: str,
        toolbox: Toolbox,
        model: ChatModel,
        *,
        mode: Mode = "auto",
        budget: Budget | None = None,
        plan_budget: Budget = PLAN_BUDGET,
        focus_paths: Sequence[str] = (),
        allow_clarification: bool = True,
        memory: Memory | None = None,
        on_step: Callable[[Step], None] | None = None,
    ) -> None:
        self.steps: list[Step] = []
        self.usage = RunUsage()
        self.toolbox = toolbox
        self._conversation = Conversation(
            question, toolbox, memory, mode=mode, focus_paths=focus_paths
        )
        self._model = model
        self._mode = mode
        self._is_planning = mode == "plan"
        self._budget = plan_budget if self._is_planning else budget or Budget()
        self._plan_budget = plan_budget
        self._on_step = on_step
        self._can_ask = allow_clarification and self._conversation.may_ask
        # These two never change during a run. Providers check that earlier reasoning still
        # belongs to the same prompt and tools, and reject the request if it does not.
        self._system = prompts.system_prompt(mode, self._can_ask)
        self._tools = (
            *toolbox.definitions,
            *([SUBMIT_ANSWER] if mode != "plan" else []),
            *([START_PLAN] if mode == "auto" else []),
            *([self._plan_tool()] if mode != "answer" else []),
            *([ASK_USER] if self._can_ask else []),
        )
        self._fixed_tokens = estimate_tokens(self._system, *map(str, self._tools))
        self._history = _History(tokens=self._fixed_tokens)
        self._started = 0.0
        self._limits = _Limits(0.0, 0.0)
        self._asked_to_submit = False
        self._has_reply = False
        self._searches: set[str] = set(self._conversation.searches)
        self._corrections = 0
        self._reviews = 0
        self._rejected: tuple[object, Review] | None = None
        # The last submission that was sent back, repaired. It is used if no better one follows.
        self._fallback: Answer | None = None

    async def run(self) -> Answer | Clarification:
        """Investigate once. Raises InvestigationFailed, or CancelledError when cancelled."""
        self._started = _now()
        self._limits = self._new_limits()
        if self._conversation.is_planning and self._mode == "auto":
            self._start_planning()
        ending = self._conversation.with_notices(await self._investigate(), self._is_planning)
        logger.info(
            "Investigation ended: %s after %d requests, %d tool calls, %d tokens",
            ending.stop_reason,
            self.usage.turns,
            self.usage.tool_calls,
            self._tokens_used,
        )
        return ending

    def remember(self, ending: Answer | Clarification) -> Memory:
        """What the next turn of the conversation needs from this one."""
        return self._conversation.remember(
            ending, is_planning=self._is_planning, searches=self._searches
        )

    def _plan_tool(self) -> Tool:
        revises = self._conversation.plan is not None
        return submit_plan_tool(self.toolbox.aliases.values(), revises=revises)

    def _new_limits(self) -> _Limits:
        seconds = self._budget.seconds
        answer_by = self._started + seconds
        reserve = min(seconds / 3, MAX_PLAN_SECONDS if self._is_planning else MAX_FINAL_SECONDS)
        return _Limits(answer_by - reserve, answer_by)

    def _start_planning(self) -> None:
        """Raise the limits. The research goes on, even if the smaller ones were reached."""
        if self._is_planning:
            return
        self._is_planning = True
        old, new = self._budget, self._plan_budget
        self._budget = Budget(
            **{
                item.name: max(getattr(old, item.name), getattr(new, item.name))
                for item in fields(Budget)
            }
        )
        self._limits = self._new_limits()

    @property
    def _finish_tool(self) -> str:
        return SUBMIT_PLAN if self._is_planning else SUBMIT_ANSWER.name

    async def _investigate(self) -> Answer | Clarification:
        try:
            seed = await build_seed(
                self._run_tool,
                self.toolbox,
                self._conversation.request,
                self._conversation.focus_paths,
                include_source=self._budget.requests <= SMALL_BUDGET_REQUESTS,
                earlier=self._conversation.earlier(),
                query=self._conversation.query,
                again=self._conversation.code_to_show(),
            )
        except SeedError:
            raise InvestigationFailed(REPO_UNREADABLE) from None

        following = _Next(remarks=(seed,))
        while True:
            self._prepare_request(following)
            is_final = self._limits.reached is not None
            try:
                reply = await self._ask()
            except InvestigationFailed:
                if self._fallback is None:
                    raise
                logger.warning("The model failed during a correction; keeping the last answer")
                return self._finish(None)
            if reply is None:
                if is_final and not self._has_reply:
                    raise InvestigationFailed("The LLM provider did not reply in time")
                if is_final:
                    return self._finish(self._draft_from_notes())
                # A timeout may fire just before its deadline, so the clock is not asked again.
                self._limits.reached = TIME_LIMIT
                following = _Next(remarks=(prompts.REQUEST_STOPPED,))
                continue
            handled = await self._handle(reply)
            if not isinstance(handled, _Next):
                return handled
            if is_final and self._is_spent():
                return self._finish(
                    self._draft_from_invalid_call(reply) or self._draft_from_notes()
                )
            following = handled

    # --- Requests ---

    def _prepare_request(self, following: _Next) -> None:
        """Add the next message, with our notes after any tool results."""
        history, limits, budget = self._history, self._limits, self._budget
        results, remarks = following.results, list(following.remarks)
        size = history.tokens + _size(results, remarks)
        if results and size > budget.context_tokens:
            restart = build_restart(
                self.toolbox,
                self._conversation.request,
                results,
                budget.context_tokens // 2,
                self._conversation.earlier(),
            )
            self.toolbox.forget_results()
            history = self._history = _History(tokens=self._fixed_tokens)
            results, remarks = (), [restart, *remarks]
        if self._is_planning and not history.has_guide:
            history.has_guide = True
            remarks.append(prompts.PLANNING_GUIDE)
        size = history.tokens + _size(results, remarks)

        limits.reached = limits.reached or self._limit_reached(size)
        if limits.reached is not None:
            limits.final_requests += 1
            remarks.append(prompts.final_note(limits.reached, self._finish_tool))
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
            return TIME_LIMIT
        # One more round and the final request must both fit.
        if self._tokens_used + 2 * (prompt_tokens + ROUND_TOKENS) > budget.tokens:
            return "the token limit is reached"
        if self._limits.stuck_turns >= STUCK_TURNS:
            return "the last turns found nothing new"
        return None

    async def _ask(self) -> ModelReply | None:
        """Send the history. None means that time ran out first."""
        try:
            reply = await self._complete(self._system, self._history.messages, self._tools)
        except LLMError as error:
            raise InvestigationFailed(_failure_message(error)) from error
        if reply is None:
            return None
        self._has_reply = True
        # The provider's own count replaces our estimate.
        self._history.tokens = reply.usage.input_tokens or self._history.tokens
        if reply.finish_reason == "blocked":
            raise InvestigationFailed("The LLM provider declined to answer this question")
        return reply

    async def _complete(
        self, system: str, messages: Sequence[Message], tools: Sequence[Tool]
    ) -> ModelReply | None:
        """Send one request and count it. None means that time ran out first."""
        limits = self._limits
        deadline = limits.research_until if limits.reached is None else limits.answer_by
        if _now() >= deadline:
            return None
        self.usage.turns += 1
        scope = asyncio.timeout_at(deadline)
        try:
            async with scope:
                reply = await self._model.complete(system, tuple(messages), tools)
        except TimeoutError:
            if not scope.expired():
                raise
            return None
        self.usage.turns += reply.attempts - 1
        self.usage.input_tokens += reply.usage.input_tokens
        self.usage.output_tokens += reply.usage.output_tokens
        return reply

    def _can_research(self) -> bool:
        """Whether at least one more request fits before the final one."""
        return self._limits.reached is None and self._limit_reached(self._history.tokens) is None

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

    async def _handle(self, reply: ModelReply) -> Answer | Clarification | _Next:
        message, is_final = reply.message, self._limits.reached is not None
        text = message.text.strip()
        is_cut = reply.finish_reason == "truncated"
        if is_cut and is_final and text and not message.tool_calls:
            return self._finish(self._text_draft(text, "The text was cut off at the length limit."))
        if is_cut:
            cut_off = prompts.PLAN_CUT_OFF if self._is_planning else prompts.REPLY_CUT_OFF
            return _Next(remarks=(cut_off,))
        if reply.finish_reason == "malformed" or not (message.tool_calls or text):
            return _Next(remarks=(prompts.REPLY_UNREADABLE,))

        self._history.messages.append(message)
        self._history.tokens += reply.usage.output_tokens or estimate_tokens(text)
        if message.tool_calls:
            return await self._handle_calls(message.tool_calls)
        if is_final or self._asked_to_submit:
            return self._finish(self._text_draft(text))
        self._asked_to_submit = True
        return _Next(remarks=(prompts.ask_for_submission(self._finish_tool),))

    async def _handle_calls(self, calls: Sequence[ToolCall]) -> Answer | Clarification | _Next:
        """A valid finishing call wins. Otherwise run the calls and answer them in order."""
        refused: dict[int, str] = {}
        started: set[int] = set()
        for position, call in enumerate(calls):
            try:
                if call.name == SUBMIT_ANSWER.name and self._mode != "plan":
                    return await self._judge(read_answer(call, self._stop_reason))
                if call.name == SUBMIT_PLAN and self._mode != "answer":
                    self._start_planning()
                    return await self._judge(read_call(call, SubmitPlanArguments))
                if call.name == START_PLAN.name and self._mode == "auto":
                    read_call(call, StartPlanArguments)
                    self._start_planning()
                    started.add(position)
                if call.name == ASK_USER.name and self._can_ask:
                    questions = read_questions(call)
                    if self._mode == "auto" and any(x.name == START_PLAN.name for x in calls):
                        self._start_planning()
                    return questions
            except ToolInputError as error:
                refused[position] = str(error)

        research = 0
        for position, call in enumerate(calls):
            if position in refused or position in started or call.name == "update_notes":
                continue
            if self._limits.reached is not None:
                refused[position] = prompts.finish_first(self._finish_tool)
            elif research >= CALLS_PER_TURN:
                refused[position] = f"Not run: one turn may have {CALLS_PER_TURN} calls. Ask again."
            elif self.usage.tool_calls >= self._budget.tool_calls:
                refused[position] = "Not run: all tool calls are used."
            else:
                research += 1
                self.usage.tool_calls += 1

        allowed = {i: call for i, call in enumerate(calls) if i not in refused and i not in started}
        outcomes = await self._run_together(allowed)
        results = []
        for position, call in enumerate(calls):
            if position in outcomes:
                results.append(outcomes[position].result)
            elif position in started:
                results.append(ToolResult(call.id, call.name, prompts.START_PLAN_REPLY))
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
            _, running = await asyncio.wait(tasks.values(), timeout=max(0.0, deadline - _now()))
            if running:
                limits.reached = limits.reached or TIME_LIMIT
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
        if outcome.result.name in SEARCH_TOOLS and not outcome.result.is_error:
            self._searches.add(outcome.result.name)
        if self._on_step is not None:
            self._on_step(step)
        return outcome

    # --- Checking a submission ---

    async def _judge(self, draft: Draft | SubmitPlanArguments) -> Answer:
        """Accept a submission, or raise ToolInputError to have the model correct it."""
        plan = None
        content: object
        if isinstance(draft, Draft):
            answer, problems = self._check(draft)
            content = (draft.text, draft.flow)
        else:
            plan = await self._check_plan(draft)
            answer, problems = plan.answer, list(plan.problems)
            content = draft.model_dump(exclude={"confidence", "limitations"})
        if problems and self._corrections < MAX_CORRECTIONS and not self._is_spent():
            self._corrections += 1
            self._send_back(answer, prompts.rejected, problems)
        if problems:
            return answer
        if self._rejected is not None and self._rejected[0] == content:
            # Nothing was changed after the review, so its findings still hold.
            return _with_findings(answer, self._rejected[1])
        if not self._needs_review(answer):
            return answer

        self._reviews += 1
        review = await self._review(plan or draft)
        if review is None:
            return weaken(answer, "medium", NOT_REVIEWED)
        if not review.has_findings:
            return answer
        self._rejected = (content, review)
        answer = _with_findings(answer, review)
        if self._is_spent():
            return answer
        self._send_back(answer, prompts.review_rejected, review.for_model())

    def _check(self, draft: Draft) -> tuple[Answer, list[str]]:
        """The answer with everything invalid repaired, and what the model should correct."""
        grounded = ground(draft, self.toolbox.evidence, self.toolbox.aliases)
        answer, problems = grounded.answer, list(grounded.problems)
        if draft.kind == "not_found" and len(self._searches) < MIN_SEARCH_TOOLS:
            answer = weaken(answer, "low", "Only one way of searching was tried.")
            if self._can_research():
                problems.append(prompts.SEARCH_MORE)
        return answer, problems

    async def _check_plan(self, given: SubmitPlanArguments) -> CheckedPlan:
        try:
            return await check_plan(
                given,
                self.toolbox,
                self._stop_reason,
                can_read=self._can_research(),
                earlier=self._conversation.plan,
            )
        except Exception as error:
            # The error could quote source text.
            logger.warning("The plan could not be checked: %s", type(error).__name__)
            raise InvestigationFailed(REPO_UNREADABLE) from None

    def _send_back(
        self, answer: Answer, reason: Callable[[str], str], points: Sequence[str]
    ) -> NoReturn:
        self._fallback = answer
        logger.info("%s sent back with %d points", answer.kind.capitalize(), len(points))
        finish = SUBMIT_PLAN if answer.kind == "plan" else SUBMIT_ANSWER.name
        raise ToolInputError("\n".join([reason(finish), *(f"- {point}" for point in points)]))

    def _needs_review(self, answer: Answer) -> bool:
        """Review what is easy to get wrong, if a request for the correction is left as well."""
        if answer.kind == "not_found" or self._reviews >= self._budget.review_rounds:
            return False
        if answer.kind == "plan":
            return self._can_research()
        files = {(item.repo_id, item.path) for item in answer.citations}
        is_risky = bool(answer.flow) or len(files) > 1 or answer.confidence == "low"
        return is_risky and self._can_research()

    async def _review(self, submitted: Draft | CheckedPlan) -> Review | None:
        request = self._conversation.for_review()
        try:
            if isinstance(submitted, CheckedPlan):
                system = prompts.PLAN_REVIEW_SYSTEM
                messages = await plan_review_messages(
                    request, submitted, self.toolbox, self._conversation.plan
                )
            else:
                system = prompts.REVIEW_SYSTEM
                messages = await review_messages(request, submitted, self.toolbox)
            reply = await self._complete(system, messages, (SUBMIT_REVIEW,))
        except Exception as error:
            # The result stands without a review. The error could quote source text.
            logger.warning("The review failed: %s", type(error).__name__)
            return None
        return None if reply is None else read_review(reply)

    # --- Endings without a valid submission ---

    def _finish(self, draft: Draft | None) -> Answer:
        """End with the last submission if there was one, and otherwise with this draft."""
        if self._fallback is not None:
            return replace(self._fallback, stop_reason=self._stop_reason)
        assert draft is not None
        return self._check(draft)[0]

    def _draft_from_invalid_call(self, reply: ModelReply) -> Draft | None:
        """Keep the text of a last submission that only had the wrong shape."""
        for call in reply.message.tool_calls:
            text = call.arguments.get("answer") if call.name == SUBMIT_ANSWER.name else None
            if isinstance(text, str) and text.strip():
                return self._text_draft(text)
        return None

    def _text_draft(self, text: str, *limitations: str) -> Draft:
        if self._is_planning:
            limitations = (PLAN_UNFINISHED, *limitations)
        return text_draft(text, self._stop_reason, limitations)

    def _draft_from_notes(self) -> Draft:
        notes = self.toolbox.notes
        lines = [f"- {finding}" for finding in notes.findings]
        what = "a plan" if self._is_planning else "an answer"
        ended = f"The investigation ended before {what} was written"
        text = (
            "\n".join([f"{ended}. Findings so far:", *lines])
            if lines
            else f"{ended}, and no findings were saved."
        )
        reason = f"No complete {what.split()[1]}: {self._limits.reached}."
        return self._text_draft(text, reason, *notes.todo)


def _with_findings(answer: Answer, review: Review) -> Answer:
    return weaken(answer, one_lower(answer.confidence), *review.for_reader())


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
