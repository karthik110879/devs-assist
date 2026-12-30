"""Planning runs of the investigation loop, driven by a scripted model over the fixture repos."""

import asyncio
import logging
from dataclasses import replace
from typing import Any

import pytest
from fake_llm import text_reply, tool_reply
from test_agent_loop import (
    CHOICE,
    CLEAN,
    READ,
    SUBMIT,
    Script,
    _last_message,
    _never,
    _note,
    _requests,
    _run,
    _start,
    _with,
)

from app.connectors.llm.base import LLMUnavailable, ModelReply, Usage
from app.engine.agent import (
    PLAN_BUDGET,
    Answer,
    Budget,
    Clarification,
    Investigation,
    InvestigationFailed,
    loop,
    prompts,
)
from app.engine.agent.loop import NOT_REVIEWED, PLAN_UNFINISHED

NOTIFIER = "app/services/notifier.rb"
JOBS = "app/controllers/jobs_controller.rb"
REQUEST = "Let Notifier.call take an urgent flag"
READ_BOTH = (
    ("read_code", {"path": NOTIFIER}),
    ("read_code", {"path": JOBS}),
    ("find_references", {"symbol": "Notifier.call"}),
)
START = tool_reply(("start_plan", {"change": "Add an urgent flag"}), *READ_BOTH)
CODE = "  def self.call(job, urgent: false)\n  end"
CHANGE = {"path": NOTIFIER, "action": "modify", "symbols": ["Notifier.call"], "code": CODE}
CALLER = {"path": JOBS, "effect": "No change needed, because the flag is optional"}
FINDINGS = tool_reply(
    ("submit_review", {"unsupported": [], "gaps": ["No test covers the urgent flag"]})
)
NO_REVIEW = replace(PLAN_BUDGET, review_rounds=0)


def _plan_reply(*files: dict[str, Any], **more: Any) -> ModelReply:
    arguments = {
        "title": "Add an urgent flag",
        "goal": "Callers can mark a mail as urgent",
        "current_behavior": "The notifier takes only a job [E1].",
        "approach": "Add an optional keyword",
        "steps": [{"description": "Add the keyword", "files": list(files or (CHANGE,))}],
        "tests": [],
        "acceptance_criteria": ["Notifier.call(job, urgent: true) works"],
        "confidence": "high",
        "impact": [CALLER],
        **more,
    }
    return tool_reply(("submit_plan", arguments))


PLAN = _plan_reply()


def _begin(*script: Script, **options: Any) -> Investigation:
    return _start(*script, question=REQUEST, **{"plan_budget": NO_REVIEW, **options})


def _plan_of(ending: Answer | Clarification) -> Answer:
    assert isinstance(ending, Answer) and ending.kind == "plan" and ending.plan is not None
    return ending


def _reviews(investigation: Investigation) -> list[Any]:
    return [item for item in _requests(investigation) if item[0] == prompts.PLAN_REVIEW_SYSTEM]


# --- The acceptance cases ---


def test_a_plan_names_the_files_and_the_caller() -> None:
    investigation = _begin(START, PLAN)
    ending = _plan_of(_run(investigation))
    assert (ending.confidence, ending.limitations, ending.stop_reason) == ("high", (), "answered")
    assert [file.path for step in ending.plan.steps for file in step.files] == [NOTIFIER]
    assert [(item.path, item.examined) for item in ending.plan.impact] == [(JOBS, True)]
    assert ending.citations and "[1]" in ending.plan.current_behavior
    assert ending.text.startswith("# Add an urgent flag") and CODE in ending.text


def test_a_missed_caller_is_sent_back() -> None:
    investigation = _begin(START, _plan_reply(impact=[]), PLAN)
    assert _plan_of(_run(investigation)).confidence == "high"
    (result,) = _last_message(investigation).results
    assert result.is_error and f"{JOBS} uses Notifier.call" in result.content
    assert prompts.rejected("submit_plan") in result.content


def test_a_file_that_does_not_exist_never_reaches_the_plan() -> None:
    invented = _plan_reply(CHANGE, {**CHANGE, "path": "app/mailers/urgent.rb", "symbols": []})
    investigation = _begin(START, invented, invented, invented)
    ending = _plan_of(_run(investigation))
    assert "no file app/mailers/urgent.rb" in _last_message(investigation).results[0].content
    assert investigation.usage.turns == 4
    assert [file.path for step in ending.plan.steps for file in step.files] == [NOTIFIER]
    assert ending.confidence == "low" and "urgent.rb" not in ending.text


@pytest.mark.parametrize("mode", ["auto", "plan"])
def test_an_unclear_request_can_end_in_a_question(mode: str) -> None:
    asked = tool_reply(("ask_user", {"questions": [CHOICE]}))
    assert isinstance(_run(_begin(START, asked, mode=mode)), Clarification)


def test_without_questions_the_plan_states_its_assumptions() -> None:
    given = _plan_reply(assumptions=["Mails go out at once"])
    ending = _plan_of(_run(_begin(START, given, mode="plan", allow_clarification=False)))
    assert ending.plan.assumptions == ("Mails go out at once",)
    assert "## Assumptions\n\n- Mails go out at once" in ending.text


# --- Modes and limits ---


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("auto", {"submit_answer", "start_plan", "submit_plan"}),
        ("answer", {"submit_answer"}),
        ("plan", {"submit_plan"}),
    ],
)
def test_each_mode_offers_its_own_endings(mode: str, expected: set[str]) -> None:
    script = [tool_reply(*READ_BOTH), PLAN] if mode == "plan" else [SUBMIT]
    investigation = _begin(*script, mode=mode)
    _run(investigation)
    system, _, definitions = _requests(investigation)[0]
    endings = {"submit_answer", "start_plan", "submit_plan"}
    assert {tool.name for tool in definitions} & endings == expected
    assert all((name in system) == (name in expected) for name in endings)
    assert "{" not in system
    assert (prompts.PLANNING_GUIDE in _note(investigation, 0)) == (mode == "plan")


@pytest.mark.parametrize(
    ("mode", "call"), [("answer", PLAN), ("answer", START), ("plan", SUBMIT), ("plan", START)]
)
def test_a_tool_of_another_mode_does_not_exist(mode: str, call: ModelReply) -> None:
    last = SUBMIT if mode == "answer" else PLAN
    investigation = _begin(call, tool_reply(*READ_BOTH), last, mode=mode)
    _run(investigation)
    assert "no such tool" in _last_message(investigation, 1).results[0].content


def test_starting_a_plan_raises_the_limits() -> None:
    investigation = _begin(START, READ, PLAN)
    _run(investigation)
    results = _last_message(investigation, 1).results
    assert results[0].content == prompts.START_PLAN_REPLY and not results[0].is_error
    assert not any(item.is_error for item in results)
    # Starting is free. The other three calls ran beside it.
    note = _note(investigation, 1)
    assert "7 requests left including this one, and 27 tool calls" in note
    assert prompts.PLANNING_GUIDE in note
    assert prompts.PLANNING_GUIDE not in _note(investigation, 2)


def test_starting_twice_changes_nothing() -> None:
    investigation = _begin(START, START, PLAN)
    _plan_of(_run(investigation))
    assert prompts.PLANNING_GUIDE not in _note(investigation, 2)


def test_larger_answer_limits_are_kept() -> None:
    investigation = _begin(START, PLAN, budget={"requests": 12, "seconds": 900.0})
    _run(investigation)
    assert "11 requests left" in _note(investigation, 1)
    limits = investigation._limits
    assert limits.answer_by - limits.research_until == loop.MAX_PLAN_SECONDS


def test_a_plan_can_start_on_the_last_request_of_an_answer() -> None:
    investigation = _begin(START, PLAN, budget={"requests": 1})
    assert "the request limit is reached" not in _note_after(investigation, 1)
    assert "7 requests left" in _note(investigation, 1)


def _note_after(investigation: Investigation, request: int) -> str:
    assert _plan_of(_run(investigation)).stop_reason == "answered"
    return _note(investigation, request)


def test_a_plan_that_was_never_announced() -> None:
    investigation = _begin(
        tool_reply(*READ_BOTH), _plan_reply(impact=[]), PLAN, budget={"requests": 2}
    )
    assert _plan_of(_run(investigation)).stop_reason == "answered"
    assert prompts.PLANNING_GUIDE in _note(investigation)


def test_an_answer_is_still_possible_after_starting() -> None:
    ending = _run(_begin(START, SUBMIT))
    assert isinstance(ending, Answer) and ending.kind == "answer" and ending.plan is None


def test_the_guide_survives_a_new_history() -> None:
    long = _with(READ, usage=Usage(input_tokens=99_990, output_tokens=10))
    investigation = _begin(START, long, PLAN)
    _run(investigation)
    (fresh,) = _requests(investigation)[2][1]
    assert REQUEST in fresh.text and fresh.text.count(prompts.PLANNING_GUIDE) == 1


# --- Review ---


def test_a_plan_is_reviewed_with_its_callers() -> None:
    investigation = _begin(START, PLAN, CLEAN, plan_budget=PLAN_BUDGET)
    ending = _plan_of(_run(investigation))
    assert ending.confidence == "high" and ending.limitations == ()
    ((_, messages, _),) = _reviews(investigation)
    text = messages[0].text
    assert text.startswith(f"Request:\n{REQUEST}") and "takes only a job [E1]" in text
    assert f"Files that use the changed code:\n\n- {JOBS}" not in text
    assert f"Files that use the changed code:\n- {JOBS} uses Notifier.call (line 16)" in text
    assert f"Step 1 changes Notifier.call, {NOTIFIER}:2-3\n2|   def self.call(job)" in text
    assert "Starting context" not in text


def test_a_gap_starts_another_round() -> None:
    better = _plan_reply(tests=["spec/notifier_spec.rb covers the flag"])
    investigation = _begin(START, PLAN, FINDINGS, better, plan_budget=PLAN_BUDGET)
    ending = _plan_of(_run(investigation))
    assert ending.confidence == "high" and ending.plan.tests
    (result,) = _last_message(investigation).results
    assert "Not covered: No test covers the urgent flag" in result.content
    assert prompts.review_rejected("submit_plan") in result.content


@pytest.mark.parametrize("last", [PLAN, LLMUnavailable("fake")], ids=["unchanged", "outage"])
def test_findings_stay_if_the_plan_is_not_improved(last: Script) -> None:
    ending = _plan_of(_run(_begin(START, PLAN, FINDINGS, last, plan_budget=PLAN_BUDGET)))
    assert ending.confidence == "medium"
    assert ending.limitations == ("Not covered: No test covers the urgent flag",)


def test_a_failed_review_is_not_an_approval() -> None:
    script = (START, PLAN, LLMUnavailable("fake"))
    ending = _plan_of(_run(_begin(*script, plan_budget=PLAN_BUDGET)))
    assert ending.confidence == "medium" and ending.limitations == (NOT_REVIEWED,)


# --- Unfinished plans ---


def test_a_cut_off_plan_is_asked_for_with_less_code() -> None:
    investigation = _begin(START, _with(PLAN, finish_reason="truncated"), PLAN)
    _plan_of(_run(investigation))
    assert prompts.PLAN_CUT_OFF in _note(investigation)


@pytest.mark.parametrize(
    "last",
    [READ, text_reply("Add a flag [E1]"), tool_reply(("submit_plan", {"title": "Only this"}))],
    ids=["research", "plain text", "wrong shape"],
)
def test_without_a_plan_the_findings_are_returned(last: ModelReply) -> None:
    budget = replace(NO_REVIEW, requests=2)
    ending = _run(_begin(START, last, budget={"requests": 1}, plan_budget=budget))
    assert isinstance(ending, Answer) and ending.kind == "answer" and ending.plan is None
    assert ending.confidence == "low" and ending.limitations[0] == PLAN_UNFINISHED


def test_a_slow_plan_keeps_the_one_that_was_sent_back() -> None:
    budget = replace(NO_REVIEW, seconds=1.5)
    script = (START, _plan_reply(impact=[]), _never, _never)
    ending = _plan_of(_run(_begin(*script, budget=Budget(seconds=1.5), plan_budget=budget)))
    assert [(item.path, item.examined) for item in ending.plan.impact] == [(JOBS, False)]
    assert ending.stop_reason == "budget_exhausted"


def test_an_unreadable_repo_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_args: Any, **_options: Any) -> None:
        raise ConnectionError("secret")

    monkeypatch.setattr(loop, "check_plan", broken)
    with pytest.raises(InvestigationFailed, match="could not be read"):
        asyncio.run(_begin(START, PLAN).run())


def test_logs_hold_nothing_from_the_plan(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="app"):
        _run(_begin(START, _plan_reply(impact=[]), PLAN, FINDINGS, PLAN, plan_budget=PLAN_BUDGET))
    assert "Plan sent back with 1 points" in caplog.text
    for private in ("urgent", "Notifier", "notifier", "self.call", "No test"):
        assert private not in caplog.text
