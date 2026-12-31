"""The investigation loop, driven by a scripted model over the fixture repos."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

import pytest
from fake_llm import FakeChatModel, text_reply, tool_reply
from retrieval_world import World, fixture_files

from app.connectors.llm.base import (
    AssistantMessage,
    LLMAuthError,
    LLMError,
    LLMQuotaExhausted,
    LLMTimeout,
    LLMUnavailable,
    ModelReply,
    ToolCall,
    ToolResultsMessage,
    Usage,
    UserMessage,
)
from app.engine.agent import (
    Answer,
    Budget,
    Clarification,
    Investigation,
    InvestigationFailed,
    Step,
    Toolbox,
    prompts,
    tools,
)
from app.engine.agent.context import build_restart
from app.engine.agent.loop import CALLS_PER_TURN, NOT_REVIEWED
from app.engine.agent.review import MAX_CODE_CHARS, SUBMIT_REVIEW

QUESTION = "How is a job published?"
RAILS = {**fixture_files("rails_app"), "README.md": "# Board\n\nHow to publish a job.\n"}
ANSWER = {"kind": "answer", "answer": "Job tracks it [E1]", "confidence": "high"}
SUBMIT = tool_reply(("submit_answer", ANSWER))
CHOICE = {"question": "Which job?", "options": ["The model", "The background job"]}
READ = tool_reply(("read_code", {"symbols": ["Job"]}))
NOTES = tool_reply(("update_notes", {"todo": ["check mailers"], "findings": ["Job tracks [E1]"]}))
GREP = tool_reply(("grep_code", {"pattern": "kafka"}))
NOT_FOUND = tool_reply(
    ("submit_answer", {"kind": "not_found", "answer": "No Kafka here", "confidence": "high"})
)
Script = ModelReply | LLMError | Callable[[], Awaitable[ModelReply]]


def _toolbox(*names: str) -> Toolbox:
    world = World()
    return world.toolbox(
        *[
            asyncio.run(world.add(name, RAILS, f"https://github.com/acme/{name}.git"))
            for name in names or ("shop",)
        ]
    )


def _start(*script: Script, question: str = QUESTION, **options: Any) -> Investigation:
    toolbox = options.pop("toolbox", None) or _toolbox()
    if isinstance(options.get("budget"), dict):
        options["budget"] = Budget(**options["budget"])
    return Investigation(question, toolbox, FakeChatModel(*script), **options)


def _requests(investigation: Investigation) -> list[tuple[str, list[Any], list[Any]]]:
    return investigation._model.requests  # type: ignore[attr-defined]


def _last_message(investigation: Investigation, request: int = -1) -> Any:
    return _requests(investigation)[request][1][-1]


def _note(investigation: Investigation, request: int = -1) -> str:
    message = _last_message(investigation, request)
    return message.text if isinstance(message, UserMessage) else message.note


def _parts(ending: Answer | Clarification) -> tuple[Any, ...]:
    assert isinstance(ending, Answer)
    return ending.kind, ending.text, ending.confidence, ending.limitations, ending.stop_reason


def _run(investigation: Investigation) -> Answer | Clarification:
    ending = asyncio.run(investigation.run())
    _check_conversation(investigation)
    return ending


def _check_conversation(investigation: Investigation) -> None:
    """What every provider requires of a conversation, whatever happened in it."""
    reviews = (prompts.REVIEW_SYSTEM, prompts.PLAN_REVIEW_SYSTEM)
    requests = [item for item in _requests(investigation) if item[0] not in reviews]
    for system, messages, definitions in requests:
        assert (system, definitions) == (requests[0][0], requests[0][2])
        assert isinstance(messages[0], UserMessage)
        assert not isinstance(messages[-1], AssistantMessage)
        for position, message in enumerate(messages):
            calls = message.tool_calls if isinstance(message, AssistantMessage) else ()
            if calls:
                results = messages[position + 1].results
                assert [item.call_id for item in results] == [call.id for call in calls]
            if isinstance(message, ToolResultsMessage):
                assert messages[position - 1].tool_calls
    for earlier, later in zip(requests, requests[1:], strict=False):
        assert later[1][: len(earlier[1])] == earlier[1] or len(later[1]) == 1


def _with(reply: ModelReply, **changes: Any) -> ModelReply:
    return replace(reply, **changes)


# --- Finishing ---


def test_research_then_answer() -> None:
    seen: list[Step] = []
    investigation = _start(READ, SUBMIT, on_step=seen.append)
    ending = _run(investigation)

    assert _parts(ending) == ("answer", "Job tracks it [1]", "high", (), "answered")
    (citation,) = ending.citations
    shown = investigation.toolbox.evidence.get("E1")
    assert (citation.path, citation.start_line) == (shown.path, shown.start_line)
    assert citation.url.startswith(f"https://github.com/acme/shop/blob/abc123/{shown.path}#L")
    assert investigation.usage.turns == 2 and investigation.usage.tool_calls == 1
    assert (investigation.usage.input_tokens, investigation.usage.output_tokens) == (20, 10)
    assert seen == investigation.steps
    assert seen[-1].tool == "read_code" and seen[-1].duration_ms >= 0
    assert "5 requests left" in _note(investigation, 0)
    assert "4 requests left including this one, and 19 tool calls" in _note(investigation)


def test_a_simple_question_takes_one_request() -> None:
    investigation = _start(SUBMIT)
    assert _run(investigation).stop_reason == "answered"
    assert investigation.usage.turns == 1 and investigation.usage.tool_calls == 0


def test_not_found_keeps_its_limitations() -> None:
    given = {
        "kind": "not_found",
        "answer": "No Kafka here",
        "confidence": "medium",
        "limitations": "YAML was not checked",
    }
    ending = _run(_start(GREP, tool_reply(("submit_answer", given))))
    expected = ("not_found", "No Kafka here", "medium", ("YAML was not checked",), "answered")
    assert _parts(ending) == expected


def test_asking_the_user_ends_the_run() -> None:
    ending = _run(_start(tool_reply(("ask_user", {"questions": [CHOICE]}))))
    assert isinstance(ending, Clarification) and ending.stop_reason == "needs_input"
    assert ending.questions[0].options == ["The model", "The background job"]


def test_asking_can_be_switched_off() -> None:
    investigation = _start(
        tool_reply(("ask_user", {"questions": [CHOICE]})), SUBMIT, allow_clarification=False
    )
    assert isinstance(_run(investigation), Answer)
    system, _, definitions = _requests(investigation)[0]
    assert "ask_user" not in {tool.name for tool in definitions}
    assert "You cannot ask the user" in system and "ask_user" not in system
    assert "no such tool" in _last_message(investigation).results[0].content


def test_an_answer_beside_other_calls_wins() -> None:
    investigation = _start(tool_reply(("grep_code", {"pattern": "Job"}), ("submit_answer", ANSWER)))
    assert _run(investigation).text == "Job tracks it [1]"
    assert investigation.usage.tool_calls == 0
    assert "grep_code" not in {step.tool for step in investigation.steps}


def test_an_invalid_answer_is_sent_back_while_other_calls_run() -> None:
    bad = {**ANSWER, "confidence": "certain"}
    investigation = _start(
        tool_reply(("submit_answer", bad), ("grep_code", {"pattern": "Job"})), SUBMIT
    )
    assert isinstance(_run(investigation), Answer)
    refused, found = _last_message(investigation).results
    assert refused.is_error and "confidence: " in refused.content
    assert not found.is_error


def test_plain_text_is_asked_for_once_then_kept() -> None:
    investigation = _start(text_reply("First try"), READ, text_reply("Job tracks it [E1]"))
    ending = _run(investigation)
    assert _parts(ending) == ("answer", "Job tracks it [1]", "low", (), "answered")
    assert prompts.ask_for_submission("submit_answer") in _note(investigation, 1)
    assert _requests(investigation)[1][1][1].text == "First try"


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"finish_reason": "truncated"}, prompts.REPLY_CUT_OFF),
        ({"finish_reason": "malformed"}, prompts.REPLY_UNREADABLE),
        ({"message": AssistantMessage("fake")}, prompts.REPLY_UNREADABLE),
    ],
    ids=["cut off", "malformed", "empty"],
)
def test_unusable_replies_are_dropped(changes: dict[str, Any], expected: str) -> None:
    investigation = _start(_with(text_reply("half an ans"), **changes), SUBMIT)
    assert _run(investigation).stop_reason == "answered"
    assert expected in _note(investigation)
    assert not any(isinstance(item, AssistantMessage) for item in _requests(investigation)[1][1])


# --- Checks ---


def _submit(text: str = "Job tracks it [E1]", **more: Any) -> ModelReply:
    return tool_reply(("submit_answer", {**ANSWER, "answer": text, **more}))


def test_an_invented_citation_is_sent_back() -> None:
    investigation = _start(_submit("Job tracks it [E999]"), SUBMIT)
    assert _parts(_run(investigation)) == ("answer", "Job tracks it [1]", "high", (), "answered")
    (result,) = _last_message(investigation).results
    assert result.is_error and "E999 does not exist" in result.content
    assert "submit_answer again" in result.content


def test_an_invented_citation_never_reaches_the_answer() -> None:
    invented = _submit("Job tracks it [E1] and mails [E999]")
    investigation = _start(invented, invented, invented)
    ending = _run(investigation)
    # Two corrections are asked for, then the answer is repaired.
    assert investigation.usage.turns == 3
    assert ending.text == "Job tracks it [1] and mails" and len(ending.citations) == 1
    assert ending.confidence == "medium" and "Some citations" in ending.limitations[0]


def test_the_last_request_is_repaired_at_once() -> None:
    ending = _run(_start(_submit("Job tracks it [E999]"), budget={"requests": 1}))
    assert ending.text == "Job tracks it" and ending.citations == ()
    assert ending.confidence == "low" and ending.stop_reason == "budget_exhausted"


def test_not_found_needs_a_second_kind_of_search() -> None:
    investigation = _start(NOT_FOUND, GREP, NOT_FOUND)
    assert _parts(_run(investigation)) == ("not_found", "No Kafka here", "high", (), "answered")
    assert prompts.SEARCH_MORE in _last_message(investigation, 1).results[0].content


def test_a_failed_search_does_not_count() -> None:
    failed = tool_reply(("find_symbol", {}))
    investigation = _start(failed, NOT_FOUND, GREP, NOT_FOUND)
    assert _run(investigation).confidence == "high"
    assert investigation.usage.turns == 4


def test_not_found_without_time_for_another_search() -> None:
    ending = _run(_start(NOT_FOUND, budget={"requests": 1}))
    assert ending.kind == "not_found" and ending.confidence == "low"
    assert ending.limitations == ("Only one way of searching was tried.",)


@pytest.mark.parametrize(
    "last",
    [
        LLMUnavailable("fake"),
        _with(text_reply(""), finish_reason="blocked"),
        text_reply("I already answered"),
        _with(text_reply("Job tra"), finish_reason="truncated"),
        READ,
    ],
    ids=["outage", "blocked", "plain text", "cut off", "research"],
)
def test_the_sent_back_answer_is_kept_if_no_better_one_follows(last: Script) -> None:
    first = _submit("Job tracks it [E1] and mails [E999]")
    ending = _run(_start(first, last, budget={"requests": 2}))
    assert ending.text == "Job tracks it [1] and mails" and ending.confidence == "medium"
    assert ending.stop_reason == "budget_exhausted"


def test_the_sent_back_answer_is_kept_when_time_runs_out() -> None:
    first = _submit("Job tracks it [E1] and mails [E999]")
    ending = _run(_start(first, _never, _never, budget={"seconds": 0.9}))
    assert ending.text == "Job tracks it [1] and mails"


def test_a_model_that_never_replies_is_a_failure() -> None:
    investigation = _start(_never, _never, budget={"seconds": 0.6})
    with pytest.raises(InvestigationFailed, match="did not reply in time"):
        asyncio.run(investigation.run())


def test_a_flow_across_two_repos() -> None:
    investigation = _start(SUBMIT, toolbox=_toolbox("api", "web"))
    toolbox = investigation.toolbox
    api, web = (repo for repo in toolbox.aliases)
    one = toolbox.evidence.add(api, "app/models/job.rb", 1, 2).id
    two = toolbox.evidence.add(web, "app/models/job.rb", 1, 2).id
    step = {"description": "It runs", "basis": "code"}
    split = [{**step, "evidence": [one]}, {**step, "evidence": [two]}]
    joined = [split[0], {**step, "evidence": [one, two], "basis": "inferred"}]
    investigation._model = FakeChatModel(  # type: ignore[assignment]
        _submit(f"Yes [{one}]", flow=split), _submit(f"Yes [{one}]", flow=joined)
    )
    ending = _run(investigation)
    assert "moves between api and web" in _last_message(investigation).results[0].content
    assert [item.basis for item in ending.flow] == ["code", "inferred"]
    assert {item.repo_id for item in ending.citations} == {api.repo_id, web.repo_id}


# --- Review ---

FLOW = [{"description": "Job tracks it", "evidence": ["E1"], "basis": "code"}]
CLEAN = tool_reply(("submit_review", {"unsupported": [], "gaps": []}))
CLAIM = {"claim": "Job sends mail [E1]", "reason": "E1 shows no mail"}
FINDINGS = tool_reply(("submit_review", {"unsupported": [CLAIM], "gaps": ["What fails"]}))
FLOW_ANSWER = _submit("Job sends mail [E1]", flow=FLOW)
REVIEWED = {"requests": 12, "review_rounds": 1}


def _reviews(investigation: Investigation) -> list[Any]:
    return [item for item in _requests(investigation) if item[0] == prompts.REVIEW_SYSTEM]


def test_a_supported_answer_passes_the_review() -> None:
    investigation = _start(FLOW_ANSWER, CLEAN, budget=REVIEWED)
    assert _parts(_run(investigation)) == ("answer", "Job sends mail [1]", "high", (), "answered")
    ((_, messages, definitions),) = _reviews(investigation)
    assert definitions == [SUBMIT_REVIEW] and len(messages) == 1
    text = messages[0].text
    shown = investigation.toolbox.evidence.get("E1")
    assert QUESTION in text and "Job sends mail [E1]" in text and "1. Job tracks it [E1]" in text
    assert f"E1 {shown.path}:{shown.start_line}-{shown.end_line}\n" in text
    # The research stays out of the review.
    assert "Starting context" not in text and "## " not in text
    assert investigation.usage.turns == 2 and investigation.usage.input_tokens == 20


def test_an_unsupported_claim_starts_another_round() -> None:
    better = _submit("Job tracks it [E1]", flow=FLOW)
    investigation = _start(FLOW_ANSWER, FINDINGS, READ, better, budget=REVIEWED)
    ending = _run(investigation)
    assert _parts(ending) == ("answer", "Job tracks it [1]", "high", (), "answered")
    (result,) = _last_message(investigation, 2).results
    assert result.is_error and prompts.review_rejected("submit_answer") in result.content
    assert "Not supported: Job sends mail [E1] (E1 shows no mail)" in result.content
    assert "Not covered: What fails" in result.content
    assert investigation.steps[-1].tool == "read_code"
    # One round was allowed, so the new answer is not reviewed.
    assert len(_reviews(investigation)) == 1 and investigation.usage.turns == 4


UNCONFIRMED = (
    "The cited code does not confirm this: Job sends mail",
    "Not covered: What fails",
)


def test_an_unchanged_answer_keeps_the_findings() -> None:
    budget = {"requests": 12, "review_rounds": 2}
    investigation = _start(FLOW_ANSWER, FINDINGS, FLOW_ANSWER, budget=budget)
    ending = _run(investigation)
    assert ending.confidence == "medium" and ending.limitations == UNCONFIRMED
    assert len(_reviews(investigation)) == 1


def test_a_failure_after_the_review_keeps_the_findings() -> None:
    ending = _run(_start(FLOW_ANSWER, FINDINGS, LLMUnavailable("fake"), budget=REVIEWED))
    assert ending.confidence == "medium" and ending.limitations == UNCONFIRMED
    assert ending.stop_reason == "answered"


@pytest.mark.parametrize(
    "reply",
    [
        LLMUnavailable("fake"),
        LLMQuotaExhausted("fake", daily=True),
        text_reply("Looks good"),
        tool_reply(("submit_review", {})),
        _with(CLEAN, finish_reason="truncated"),
        _with(text_reply(""), finish_reason="blocked"),
    ],
    ids=["outage", "quota", "plain text", "empty", "cut off", "blocked"],
)
def test_a_review_that_fails_is_not_an_approval(reply: Script) -> None:
    ending = _run(_start(FLOW_ANSWER, reply, budget=REVIEWED))
    assert ending.text == "Job sends mail [1]" and ending.confidence == "medium"
    assert ending.limitations == (NOT_REVIEWED,)


def test_a_slow_review_leaves_the_answer() -> None:
    ending = _run(_start(FLOW_ANSWER, _never, budget={**REVIEWED, "seconds": 0.9}))
    assert ending.limitations == (NOT_REVIEWED,)


@pytest.mark.parametrize(
    ("answer", "budget"),
    [
        (FLOW_ANSWER, {"requests": 12}),
        (FLOW_ANSWER, {"requests": 2, "review_rounds": 1}),
        (SUBMIT, REVIEWED),
    ],
    ids=["no rounds", "no request for a correction", "simple answer"],
)
def test_when_there_is_no_review(answer: ModelReply, budget: dict[str, int]) -> None:
    investigation = _start(answer, budget=budget)
    assert _run(investigation).confidence == "high"
    assert _reviews(investigation) == []


@pytest.mark.parametrize("more", [{"confidence": "low"}, {"answer": "several"}])
def test_other_answers_that_are_reviewed(more: dict[str, str]) -> None:
    investigation = _start(budget=REVIEWED)
    repo = next(iter(investigation.toolbox.aliases))
    files = ("app/models/job.rb", "app/services/notifier.rb")
    one, two = (investigation.toolbox.evidence.add(repo, path, 1, 2).id for path in files)
    text = f"Yes [{one}] [{two}]" if "answer" in more else f"Yes [{one}]"
    changes = {} if "answer" in more else more
    investigation._model = FakeChatModel(  # type: ignore[assignment]
        _submit(text, **changes), CLEAN
    )
    _run(investigation)
    assert len(_reviews(investigation)) == 1


def test_long_code_is_marked_as_not_shown() -> None:
    world = World()
    files = {**RAILS, "big.py": "x = 1  # filler filler filler\n" * (MAX_CODE_CHARS // 25)}
    investigation = _start(toolbox=world.toolbox(asyncio.run(world.add("shop", files))))
    toolbox = investigation.toolbox
    found = toolbox.evidence.add(next(iter(toolbox.aliases)), "big.py", 1, MAX_CODE_CHARS // 25)
    investigation = _start(
        _submit(f"Yes [{found.id}] and [{found.id}:2-3]", confidence="low"),
        CLEAN,
        toolbox=toolbox,
        budget=REVIEWED,
    )
    _run(investigation)
    text = _reviews(investigation)[0][1][0].text
    assert f"{found.id} big.py:1-{MAX_CODE_CHARS // 25} (lines not shown)" in text
    assert f"{found.id}:2-3 big.py:2-3\n2| x = 1" in text and len(text) < MAX_CODE_CHARS


# --- Tool calls ---


def test_parallel_calls_overlap_and_keep_their_order(monkeypatch: pytest.MonkeyPatch) -> None:
    running, most, real = 0, 0, tools.grep

    async def slow_grep(*args: Any, **options: Any) -> Any:
        nonlocal running, most
        running += 1
        most = max(most, running)
        # The first call finishes last.
        await asyncio.sleep(0.05 if args[4] == "Job" else 0.01)
        running -= 1
        return await real(*args, **options)

    monkeypatch.setattr(tools, "grep", slow_grep)
    patterns = ["Job", "track", "publish"]
    investigation = _start(
        tool_reply(*(("grep_code", {"pattern": item}) for item in patterns)), SUBMIT
    )
    _run(investigation)

    assert most == 3
    assert '"Job"' in investigation.steps[-1].summary
    for pattern, result in zip(patterns, _last_message(investigation).results, strict=True):
        assert pattern in result.content


def test_tool_errors_go_back_to_the_model() -> None:
    call = ToolCall("bad", "grep_code", {}, error="The arguments were not valid JSON.")
    unreadable = ModelReply(AssistantMessage("fake", tool_calls=(call,)), Usage(), "tool_calls")
    investigation = _start(
        tool_reply(("read_code", {"path": "nope.rb"}), ("run_shell", {}), ("find_symbol", {})),
        unreadable,
        SUBMIT,
    )
    assert _run(investigation).stop_reason == "answered"
    assert all(item.is_error for item in _last_message(investigation, 1).results)
    assert prompts.NO_PROGRESS in _note(investigation, 1)
    assert _last_message(investigation).results[0].content == call.error


def test_too_many_calls_in_one_turn() -> None:
    count = CALLS_PER_TURN + 2
    investigation = _start(
        tool_reply(*(("grep_code", {"pattern": f"x{n}"}) for n in range(count))), SUBMIT
    )
    _run(investigation)
    results = _last_message(investigation).results
    assert [item.is_error for item in results] == [False] * CALLS_PER_TURN + [True] * 2
    assert "Ask again" in results[-1].content
    assert investigation.usage.tool_calls == CALLS_PER_TURN


# --- Budgets ---


def test_the_last_request_is_for_the_answer() -> None:
    investigation = _start(READ, SUBMIT, budget={"requests": 2})
    ending = _run(investigation)
    assert _parts(ending) == ("answer", "Job tracks it [1]", "high", (), "budget_exhausted")
    assert "the request limit is reached" in _note(investigation)
    assert "requests left" not in _note(investigation)


def test_research_on_the_last_request_is_refused_and_notes_are_used() -> None:
    investigation = _start(NOTES, READ, budget={"requests": 2})
    ending = _run(investigation)
    assert isinstance(ending, Answer) and len(ending.citations) == 1
    assert "Job tracks [1]" in ending.text and ending.confidence == "low"
    assert ending.limitations == (
        "No complete answer: the request limit is reached.",
        "check mailers",
    )
    assert investigation.usage.tool_calls == 0


def test_without_notes_the_ending_says_so() -> None:
    ending = _run(_start(READ, budget={"requests": 1}))
    assert isinstance(ending, Answer) and "no findings were saved" in ending.text


@pytest.mark.parametrize(
    ("reply", "text"),
    [
        (text_reply("From text"), "From text"),
        (_with(text_reply("From cut te"), finish_reason="truncated"), "From cut te"),
        (tool_reply(("submit_answer", {**ANSWER, "confidence": "sure"})), "Job tracks it [1]"),
    ],
    ids=["plain text", "cut off", "wrong shape"],
)
def test_the_last_reply_is_kept_even_if_it_is_not_valid(reply: ModelReply, text: str) -> None:
    ending = _run(_start(reply, budget={"requests": 1}))
    assert isinstance(ending, Answer)
    assert (ending.text, ending.confidence, ending.stop_reason) == (text, "low", "budget_exhausted")


def test_retries_count_as_requests() -> None:
    investigation = _start(_with(READ, attempts=3), SUBMIT, budget={"requests": 4})
    assert _run(investigation).stop_reason == "budget_exhausted"
    assert investigation.usage.turns == 4


def test_tool_call_limit() -> None:
    three = tool_reply(*(("grep_code", {"pattern": f"x{n}"}) for n in range(3)))
    investigation = _start(three, READ, SUBMIT, budget={"tool_calls": 2})
    assert _run(investigation).stop_reason == "budget_exhausted"
    assert [item.is_error for item in _last_message(investigation, 1).results] == [0, 0, 1]
    assert "the tool call limit is reached" in _note(investigation, 1)
    # A refused call still leaves one more chance to answer.
    assert _last_message(investigation).results[0].content == prompts.finish_first("submit_answer")
    assert investigation.usage.tool_calls == 2


def test_token_limit() -> None:
    costly = _with(READ, usage=Usage(input_tokens=50_000, output_tokens=1_000))
    investigation = _start(costly, SUBMIT, budget={"tokens": 120_000})
    assert _run(investigation).stop_reason == "budget_exhausted"
    assert "the token limit is reached" in _note(investigation)


async def _never() -> ModelReply:
    await asyncio.sleep(60)
    raise AssertionError("not reached")


def test_a_slow_request_is_stopped_in_time_for_the_answer() -> None:
    investigation = _start(_never, SUBMIT, budget={"seconds": 0.9})
    assert _run(investigation).stop_reason == "budget_exhausted"
    assert prompts.REQUEST_STOPPED in _note(investigation)
    assert "the time limit is reached" in _note(investigation)


def test_a_slow_answer_falls_back_to_the_notes() -> None:
    investigation = _start(NOTES, _never, _never, budget={"seconds": 0.9})
    ending = _run(investigation)
    assert isinstance(ending, Answer) and "Job tracks [1]" in ending.text


def test_slow_tools_are_stopped_and_finished_ones_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow_grep(*_args: Any, **_options: Any) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(tools, "grep", slow_grep)
    turn = tool_reply(("grep_code", {"pattern": "Job"}), ("read_code", {"symbols": ["Job"]}))
    investigation = _start(turn, SUBMIT, budget={"seconds": 0.9})
    assert _run(investigation).stop_reason == "budget_exhausted"
    stopped, read = _last_message(investigation).results
    assert stopped.is_error and "time ran out" in stopped.content
    assert not read.is_error


def test_repeating_the_same_calls_ends_the_research() -> None:
    script = [READ, READ, READ, READ, SUBMIT]
    investigation = _start(*script, budget={"requests": 12})
    assert _run(investigation).stop_reason == "budget_exhausted"
    assert prompts.NO_PROGRESS not in _note(investigation, 1)
    assert prompts.NO_PROGRESS in _note(investigation, 2)
    assert "found nothing new" in _note(investigation, 4)


def test_new_results_reset_the_repeat_count() -> None:
    other = tool_reply(("grep_code", {"pattern": "track"}))
    investigation = _start(READ, READ, READ, other, READ, READ, SUBMIT, budget={"requests": 12})
    assert _run(investigation).stop_reason == "answered"


# --- Context size ---


def test_a_long_history_is_replaced() -> None:
    def sized(reply: ModelReply, tokens: int) -> ModelReply:
        return _with(reply, usage=Usage(input_tokens=tokens, output_tokens=10))

    investigation = _start(
        sized(NOTES, 75_000),
        sized(READ, 99_990),
        sized(READ, 10_000),
        SUBMIT,
        budget={"requests": 12},
    )
    assert _run(investigation).stop_reason == "answered"

    assert prompts.SAVE_NOTES in _note(investigation, 1)
    assert prompts.SAVE_NOTES not in _note(investigation, 0)
    (fresh,) = _requests(investigation)[2][1]
    assert QUESTION in fresh.text
    assert "- Job tracks [E1]" in fresh.text and "- check mailers" in fresh.text
    assert "## Latest result of read_code\n" in fresh.text and "include Trackable" in fresh.text
    assert "app/models/job.rb:" in fresh.text and "requests left" in fresh.text
    # The same call runs again instead of pointing to a result that is gone.
    assert "already made this exact call" not in _last_message(investigation).results[0].content


def test_results_that_do_not_fit_are_named() -> None:
    toolbox = _toolbox()
    call = ToolCall("c", "read_code", {"symbols": ["Job"]})
    result = asyncio.run(toolbox.run(call)).result
    text = build_restart(toolbox, QUESTION, [replace(result, content="x" * 9_000), result], 1_500)
    assert "Results that did not fit, ask again: read_code" in text
    assert "xxx" not in text and "include Trackable" in text


# --- Starting context ---


def test_the_seed_holds_overview_links_and_source() -> None:
    investigation = _start(SUBMIT)
    _run(investigation)
    seed = _note(investigation)
    assert seed.startswith(f"Question:\n{QUESTION}")
    order = ["## repo_overview", "## search_code", "## explore_graph", "## read_code", "Budget: "]
    places = [seed.index(title) for title in order]
    assert places == sorted(places)


def test_a_hit_without_links_does_not_lose_the_others() -> None:
    investigation = _start(SUBMIT, focus_paths=["README.md"])
    _run(investigation)
    seed = _note(investigation)
    assert "README.md has no links in the graph" in str(investigation.steps)
    assert "no links in the graph" not in seed
    assert seed.count("## explore_graph") == 4
    assert "README.md:1-3" in seed.split("## read_code")[1]


def test_a_large_budget_leaves_the_source_out() -> None:
    investigation = _start(SUBMIT, budget={"requests": 12})
    _run(investigation)
    assert "## read_code" not in _note(investigation)


def test_the_seed_covers_both_repos() -> None:
    investigation = _start(SUBMIT, toolbox=_toolbox("api", "web"))
    _run(investigation)
    seed = _note(investigation)
    assert "Repo: api" in seed and "Repo: web" in seed
    assert "[api] app/" in seed and "[web] app/" in seed


def test_focus_paths_come_first_and_unknown_ones_are_reported() -> None:
    investigation = _start(SUBMIT, focus_paths=["app/services/notifier.rb", "nowhere"])
    _run(investigation)
    seed = _note(investigation)
    first_links = seed.split("## explore_graph\n")[1]
    assert first_links.startswith("- app/services/notifier.rb")
    assert "No stored file matches nowhere" in seed


@pytest.mark.parametrize("question", ["???", "job " * 1_000])
def test_unusual_questions_still_start(question: str) -> None:
    investigation = _start(READ, SUBMIT, question=question)
    assert _run(investigation).stop_reason == "answered"
    assert question.strip() in _note(investigation, 0)


def test_an_unreadable_repo_spends_no_request(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_args: Any, **_options: Any) -> None:
        raise ConnectionError("down")

    monkeypatch.setattr(tools, "repo_overview", broken)
    investigation = _start(SUBMIT)
    with pytest.raises(InvestigationFailed, match="could not be read"):
        asyncio.run(investigation.run())
    assert _requests(investigation) == [] and investigation.usage.turns == 0


# --- Failures and cancellation ---


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (LLMQuotaExhausted("fake", daily=True), "daily LLM quota"),
        (LLMQuotaExhausted("fake"), "out of credit"),
        (LLMAuthError("fake"), "API key"),
        (LLMTimeout("fake"), "in time"),
        (LLMUnavailable("fake"), "unavailable"),
        (LLMError("fake"), "request failed"),
        (_with(text_reply(""), finish_reason="blocked"), "declined"),
    ],
    ids=["daily", "credit", "key", "timeout", "outage", "other", "blocked"],
)
def test_model_failures_keep_the_work_so_far(error: Script, message: str) -> None:
    investigation = _start(NOTES, READ, error)
    with pytest.raises(InvestigationFailed, match=message):
        asyncio.run(investigation.run())
    assert investigation.steps[-1].tool == "read_code"
    assert investigation.toolbox.notes.findings == ("Job tracks [E1]",)
    assert len(investigation.toolbox.evidence) > 0


def test_cancel_during_a_model_request() -> None:
    investigation = _start(READ, _never)

    async def cancel() -> None:
        task = asyncio.create_task(investigation.run())
        while len(_requests(investigation)) < 2:
            await asyncio.sleep(0.01)
        task.cancel()
        await task

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cancel())
    assert investigation.steps[-1].tool == "read_code"


def test_cancel_during_tool_calls_stops_them(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []

    async def slow_grep(*_args: Any, **_options: Any) -> None:
        events.append("started")
        try:
            await asyncio.sleep(60)
        finally:
            events.append("stopped")

    monkeypatch.setattr(tools, "grep", slow_grep)
    investigation = _start(
        tool_reply(("grep_code", {"pattern": "a"}), ("grep_code", {"pattern": "b"}))
    )

    async def cancel() -> None:
        task = asyncio.create_task(investigation.run())
        while len(events) < 2:
            await asyncio.sleep(0.01)
        task.cancel()
        await task

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cancel())
    assert events == ["started"] * 2 + ["stopped"] * 2


def test_logs_hold_only_numbers(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="app"):
        _run(_start(NOTES, READ, SUBMIT))
        _run(_start(_submit("mailers [E999]"), FLOW_ANSWER, FINDINGS, SUBMIT, budget=REVIEWED))
    assert "Investigation ended: answered after 3 requests" in caplog.text
    assert "Answer sent back with 2 points" in caplog.text
    for private in ("published", "tracks", "Trackable", "mail", "What fails", "E999", "You answer"):
        assert private not in caplog.text
