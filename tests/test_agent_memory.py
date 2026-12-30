"""Conversations of several turns, driven by a scripted model over the fixture repos."""

import asyncio
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from fake_llm import FakeChatModel, tool_reply
from retrieval_world import World
from test_agent_loop import (
    ANSWER,
    CHOICE,
    CLEAN,
    QUESTION,
    RAILS,
    READ,
    SUBMIT,
    Script,
    _last_message,
    _note,
    _requests,
    _run,
)
from test_agent_planning import CODE, JOBS, NO_REVIEW, NOTIFIER, PLAN, START, _plan_reply

from app.engine.agent import (
    PLAN_BUDGET,
    Answer,
    Clarification,
    Investigation,
    Memory,
    dump_memory,
    load_memory,
    memory,
    prompts,
    result_json,
)
from app.engine.agent.citations import with_evidence_ids
from app.engine.agent.evidence import EvidenceRegistry
from app.engine.retrieval.scope import PinnedRepo

ASK = tool_reply(("ask_user", {"questions": [CHOICE]}))
UNCHANGED = "The earlier plan is unchanged."


class Chat:
    """Runs one turn after another, and passes the memory on as JSON, as Postgres would."""

    def __init__(self, *names: str) -> None:
        self.world = World()
        self.repos: list[PinnedRepo] = [
            asyncio.run(self.world.add(name, RAILS)) for name in names or ("shop",)
        ]
        self.memory: Memory | None = None
        self.last: Investigation

    def ask(self, question: str, *script: Script, **options: Any) -> Any:
        self.last = Investigation(
            question,
            self.world.toolbox(*self.repos),
            FakeChatModel(*script),
            memory=self.memory,
            **{"plan_budget": NO_REVIEW, **options},
        )
        ending = _run(self.last)
        saved = json.loads(json.dumps(dump_memory(self.last.remember(ending))))
        self.memory = load_memory(saved)
        return ending

    def ingest_again(self, position: int = 0) -> None:
        repo = self.repos[position]
        now = datetime.now(UTC)
        self.world.pool.repositories[repo.repo_id]["last_ingested_at"] = now
        self.repos[position] = replace(repo, last_ingested_at=now)

    @property
    def seed(self) -> str:
        return _requests(self.last)[0][1][0].text


def _repo(name: str = "shop") -> PinnedRepo:
    return PinnedRepo(uuid4(), name, "abc", None, "https://example.com/shop.git")


# --- Evidence ids ---


def test_an_id_is_never_used_twice() -> None:
    repo, first = _repo(), EvidenceRegistry()
    for line in range(1, 6):
        first.add(repo, "a.rb", line, line)
    saved = first.save(["E2"], limit=2)
    assert [item.id for item in saved.items] == ["E2", "E5"] and saved.last_id == 5

    second = EvidenceRegistry()
    second.restore(saved, [repo])
    assert second.add(repo, "a.rb", 9, 9).id == "E6"
    assert second.add(repo, "a.rb", 2, 2).id == "E2"

    # The count goes on even if nothing was kept.
    third = EvidenceRegistry()
    third.restore(saved, [])
    assert len(third) == 0 and third.add(repo, "a.rb", 1, 1).id == "E6"


def test_lines_of_earlier_turns_are_kept_apart() -> None:
    repo, first = _repo(), EvidenceRegistry()
    first.add(repo, "a.rb", 1, 3)
    first.add(repo, "b.rb", 1, 1, shown="graph_exact")
    second = EvidenceRegistry()
    second.restore(first.save([], limit=9), [repo])
    second.add(repo, "a.rb", 3, 4)
    assert second.lines_read(repo, "a.rb") == {3, 4}
    assert second.lines_read(repo, "a.rb", ever=True) == {1, 2, 3, 4}
    assert second.was_read(repo, "a.rb", 1, 4)
    assert second.has_exact_link("E2") and not second.is_code("E2")
    assert not second.lines_read(repo, "b.rb", ever=True)


def test_a_file_that_is_only_listed_does_not_count_as_read() -> None:
    repo, evidence = _repo(), EvidenceRegistry()
    evidence.add(repo, "package.json", 1, 40, shown="listed")
    assert evidence.was_read(repo, "package.json", 1, 40)
    assert not evidence.lines_read(repo, "package.json")


def test_the_overview_only_lists_dependency_files() -> None:
    chat = Chat()
    chat.ask(QUESTION, SUBMIT)
    evidence = chat.last.toolbox.evidence
    listed = [item for item in evidence.all() if item.path == "Gemfile"]
    assert all(not evidence.is_code(item.id) for item in listed)


@pytest.mark.parametrize(
    ("text", "after_words", "expected"),
    [
        ("Saved [1], sent[2].", True, "Saved [E7], sent[E9:4-5]."),
        ("Gone [3]. Kept [4].", True, "Gone. Kept [4]."),
        ("`list[1]` and\n```\na[1]\n```\n[1]", True, "`list[1]` and\n```\na[1]\n```\n[E7]"),
        ("Why does items[1] differ from [1]?", False, "Why does items[1] differ from [E7]?"),
    ],
)
def test_numbers_become_ids_again(text: str, after_words: bool, expected: str) -> None:
    refs = ("E7", "E9:4-5", None)
    assert with_evidence_ids(text, refs, after_words=after_words) == expected


# --- Follow-ups ---


def test_a_follow_up_sees_the_earlier_turn_and_its_code() -> None:
    chat = Chat()
    first = chat.ask(QUESTION, READ, SUBMIT)
    ending = chat.ask("And what does [1] do when it is deleted?", SUBMIT)
    assert chat.seed.startswith("Question:\nAnd what does [E1] do when it is deleted?")
    assert prompts.EARLIER_TURNS in chat.seed
    assert f"User: {QUESTION}\nResult: Job tracks it [E1]" in chat.seed
    # The same id still stands for the same lines.
    assert ending.citations == first.citations and ending.limitations == ()
    search = next(step for step in chat.last.steps if step.tool == "search_code")
    assert "deleted" in search.summary and "published" in search.summary


def test_code_from_an_earlier_turn_is_shown_again() -> None:
    chat = Chat()
    read = tool_reply(("read_code", {"path": NOTIFIER}))
    chat.ask("Who sends mail?", read, SUBMIT)
    evidence = chat.last.toolbox.evidence
    (whole,) = [x for x in evidence.all() if x.path == NOTIFIER and x.start_line == 1]
    cited = {**ANSWER, "answer": f"The notifier [{whole.id}]"}
    chat.ask("Where?", read, tool_reply(("submit_answer", cited)))
    chat.ask("Kafka?", SUBMIT, budget=memory_budget())
    again = chat.seed.split("shown again\n")[1]
    assert f"{whole.id} {NOTIFIER}" in again and "class Notifier" in again


def memory_budget() -> Any:
    """Large enough that the starting context carries no source of its own."""
    return replace(PLAN_BUDGET, review_rounds=0)


def test_missing_source_does_not_stop_a_follow_up() -> None:
    chat = Chat()
    chat.ask(QUESTION, READ, SUBMIT)
    chat.world.pool.repo_sources.clear()
    chat.world.reader = type(chat.world.reader)(chat.world.pool)
    assert chat.last.toolbox.evidence.all()
    items = chat.last.toolbox.evidence.all()
    fresh = chat.world.toolbox(*chat.repos)
    assert asyncio.run(fresh.show_again(items)) == ""


def test_long_histories_are_shortened() -> None:
    chat = Chat()
    text = f"First paragraph [E1].\n\n{'Detail. ' * 2_000}"
    for number in range(memory.MAX_TURNS + 2):
        chat.ask(f"Question {number}", tool_reply(("submit_answer", {**ANSWER, "answer": text})))
    assert chat.memory is not None
    turns = chat.memory.turns
    assert len(turns) == memory.MAX_TURNS and turns[-1].question.endswith("21")
    assert {turn.text for turn in turns[:-2]} == {"First paragraph [E1]."}
    assert all(len(turn.text) <= memory.MAX_TURN_CHARS for turn in turns)
    chat.ask("One more", SUBMIT)
    earlier = chat.seed.split(prompts.EARLIER_TURNS)[1].split("End of the earlier turns.")[0]
    assert len(earlier) <= memory.MAX_TURNS_CHARS + 100


def test_evidence_is_limited_but_cited_items_stay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory, "MAX_EVIDENCE", 3)
    chat = Chat()
    chat.ask(QUESTION, READ, SUBMIT)
    assert chat.memory is not None
    ids = [item.id for item in chat.memory.evidence.items]
    assert len(ids) == 3 and "E1" in ids and chat.memory.evidence.last_id > 3


def test_the_reviewer_sees_the_whole_thread() -> None:
    chat = Chat()
    chat.ask("Let mails be urgent", START, PLAN)
    chat.ask("And for jobs?", START, PLAN, CLEAN, plan_budget=PLAN_BUDGET)
    (review,) = [x for x in _requests(chat.last) if x[0] == prompts.PLAN_REVIEW_SYSTEM]
    text = review[1][0].text
    assert text.startswith("Request:\nAnd for jobs?")
    assert f"{prompts.EARLIER_MESSAGES}\n- Let mails be urgent" in text


def test_another_repo_is_refused() -> None:
    chat = Chat()
    chat.ask(QUESTION, SUBMIT)
    other = Chat()
    other.memory = chat.memory
    with pytest.raises(ValueError, match="same repos"):
        other.ask(QUESTION, SUBMIT)


# --- Clarifications ---


def test_a_reply_continues_the_investigation() -> None:
    chat = Chat()
    notes = tool_reply(("update_notes", {"todo": [], "findings": ["Job saves [E1]"]}))
    asked = chat.ask("Publish it", notes, tool_reply(("grep_code", {"pattern": "kafka"})), ASK)
    assert isinstance(asked, Clarification)
    assert chat.memory is not None and chat.memory.turns == ()

    ending = chat.ask("a", SUBMIT)
    assert isinstance(ending, Answer)
    assert chat.seed.startswith("Question:\nPublish it\n\nYou asked the user:\n1. Which job?")
    assert "a) The model; b) The background job\nThe user replied: a" in chat.seed
    assert prompts.AFTER_REPLY in chat.seed and "Job saves [E1]" in chat.seed
    # The searches made before the question still count.
    assert "grep_code" in chat.last._searches
    assert chat.memory.pending is None
    (turn,) = chat.memory.turns
    assert turn.question == "Publish it\nWhich job? Reply: a"

    # An ordinary follow-up starts without them.
    chat.ask("Next", SUBMIT)
    assert "Job saves" not in chat.seed and "grep_code" not in chat.last._searches


def test_the_agent_asks_at_most_twice() -> None:
    chat = Chat()
    chat.ask("Publish it", ASK)
    chat.ask("the model", ASK)
    chat.ask("I said the model", ASK, SUBMIT)
    system, _, definitions = _requests(chat.last)[0]
    assert "ask_user" not in {tool.name for tool in definitions}
    assert "You cannot ask the user" in system
    assert chat.seed.count("The user replied:") == 2


def test_planning_goes_on_after_a_reply() -> None:
    chat = Chat()
    chat.ask("Make it urgent", START, ASK)
    ending = chat.ask("b", tool_reply(("read_code", {"path": NOTIFIER})), PLAN)
    assert ending.kind == "plan"
    assert prompts.PLANNING_GUIDE in _note(chat.last, 0)
    assert "8 requests left" in _note(chat.last, 0)


# --- Plan revisions ---


def _planned(*names: str) -> Chat:
    chat = Chat(*names)
    assert chat.ask("Make mails urgent", START, PLAN).kind == "plan"
    return chat


def _keep(step: int = 1, **more: Any) -> Any:
    kept = {
        "path": NOTIFIER,
        "action": "modify",
        "symbols": ["Notifier.call"],
        "code": "",
        "code_from_step": step,
    }
    return _plan_reply(kept, title="Second version", **more)


def test_a_revision_keeps_code_without_reading_it_again() -> None:
    chat = _planned()
    ending = chat.ask("Rename the plan", _keep())
    assert ending.plan.title == "Second version" and ending.confidence == "high"
    assert ending.plan.steps[0].files[0].code == CODE
    assert prompts.LATEST_PLAN + prompts.REVISE_PLAN in chat.seed and CODE in chat.seed
    assert "takes only a job [E1]" in chat.seed
    assert chat.memory is not None and chat.memory.plan is not None
    assert chat.memory.plan.title == "Second version"


def test_the_field_exists_only_with_an_earlier_plan() -> None:
    chat = _planned()

    def fields() -> dict[str, Any]:
        tool = next(x for x in _requests(chat.last)[0][2] if x.name == "submit_plan")
        steps = tool.parameters["properties"]["steps"]
        return steps["items"]["properties"]["files"]["items"]["properties"]

    assert "code_from_step" not in fields()
    chat.ask("Rename the plan", _keep())
    assert "code_from_step" in fields()


def test_an_unknown_step_is_sent_back() -> None:
    chat = _planned()
    ending = chat.ask("Rename the plan", _keep(4), _keep())
    (result,) = _last_message(chat.last).results
    assert "step 4 of the earlier plan has no code" in result.content
    assert ending.confidence == "high"


def test_changed_code_needs_a_new_look(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing(*_args: Any, **_options: Any) -> str:
        return ""

    chat = _planned()
    monkeypatch.setattr("app.engine.agent.tools.Toolbox.show_again", nothing)
    file = {"path": JOBS, "action": "modify", "symbols": ["publish"], "code": "# changed"}
    kept = {"path": NOTIFIER, "action": "modify", "code": CODE, "symbols": []}
    routes = {"path": "config/routes.rb", "effect": "No change needed"}
    changed = _plan_reply(file, kept, impact=[routes])
    read = tool_reply(("read_code", {"path": JOBS}))
    chat.ask("zzz", changed, read, changed, budget=memory_budget())
    (result,) = _last_message(chat.last, 1).results
    assert f"in {JOBS} before you suggest" in result.content
    assert NOTIFIER not in result.content


def test_the_review_names_files_that_were_dropped() -> None:
    chat = _planned()
    new = {"path": "app/services/urgent.rb", "action": "create", "code": "# new", "symbols": []}
    chat.ask("Another way", _plan_reply(new, impact=[]), CLEAN, plan_budget=PLAN_BUDGET)
    text = _requests(chat.last)[-1][1][0].text
    assert "Files that the earlier plan changed" in text and f"\n- {NOTIFIER}" in text


def test_without_a_new_plan_the_earlier_one_stays() -> None:
    chat = _planned()
    ending = chat.ask("Make it better", START, SUBMIT)
    assert UNCHANGED in ending.limitations
    assert chat.memory is not None and chat.memory.plan is not None
    # A plain question about the plan says nothing of the kind.
    assert UNCHANGED not in chat.ask("Why step 1?", SUBMIT).limitations


def test_answer_mode_sees_only_the_steps_of_a_plan() -> None:
    chat = _planned()
    chat.ask("Why step 1?", SUBMIT, mode="answer")
    assert "1. Add the keyword" in chat.seed and CODE not in chat.seed


def test_a_huge_plan_loses_its_last_code_first(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = Chat()
    steps = [
        {
            "description": f"Step {name}",
            "files": [
                {
                    "path": f"app/{name}.rb",
                    "action": "create",
                    "code": f"# {name} " + "x" * 900,
                    "symbols": [],
                }
            ],
        }
        for name in ("one", "two")
    ]
    chat.ask("Plan it", START, _plan_reply(steps=steps, impact=[]))
    monkeypatch.setattr(memory, "MAX_PLAN_CHARS", 1_800)
    chat.ask("Go on", SUBMIT)
    assert "# one x" in chat.seed and "# two x" not in chat.seed and "Step two" in chat.seed


# --- Re-ingest ---


def _cite_new(chat: Chat, reply: Any) -> Script:
    """The same reply, citing code that was seen in this turn."""

    async def step() -> Any:
        newest = chat.last.toolbox.evidence.all()[-1].id
        (call,) = reply.message.tool_calls
        arguments = json.loads(json.dumps(call.arguments).replace("[E1]", f"[{newest}]"))
        return tool_reply((call.name, arguments))

    return step


def test_old_code_is_not_reused_after_a_new_ingest() -> None:
    chat = _planned()
    chat.ingest_again()
    ending = chat.ask(
        "Rename the plan",
        _cite_new(chat, _keep()),
        tool_reply(("read_code", {"path": NOTIFIER})),
        _cite_new(chat, _keep()),
        budget=memory_budget(),
    )
    (result,) = _last_message(chat.last, 1).results
    assert f"in {NOTIFIER} before you suggest" in result.content
    assert ending.limitations[-1].startswith("shop was ingested again since the last turn")
    assert "older code, so check its claims" in chat.seed and prompts.PLAN_IS_OLDER in chat.seed
    assert "takes only a job." in chat.seed and "shown again" not in chat.seed
    assert chat.memory is not None and not chat.memory.plan_is_older
    # It is said once, not in every later turn.
    assert "ingested again" not in " ".join(chat.ask("Why?", _cite_new(chat, SUBMIT)).limitations)


def test_the_other_repo_keeps_its_evidence() -> None:
    chat = Chat("api", "web")
    chat.ask(QUESTION, SUBMIT)
    before = {x.id: x.repo.repo_id for x in chat.last.toolbox.evidence.all()}
    chat.ingest_again(0)
    fresh = chat.world.toolbox(*chat.repos)
    memory.Conversation("Next", fresh, chat.memory, mode="auto", focus_paths=())
    kept = {item.id for item in fresh.evidence.all()}
    assert kept == {name for name, repo in before.items() if repo == chat.repos[1].repo_id}


def test_a_pending_question_survives_a_new_ingest() -> None:
    chat = Chat()
    chat.ask("Publish it", tool_reply(("update_notes", {"todo": [], "findings": ["Old"]})), ASK)
    chat.ingest_again()
    chat.ask("a", _cite_new(chat, SUBMIT))
    assert "Publish it" in chat.seed and "- Old" not in chat.seed


# --- Results and logs ---


def test_the_result_of_the_contract() -> None:
    chat = Chat()
    ending = chat.ask(QUESTION, SUBMIT)
    result = result_json(ending, chat.last.usage, FakeChatModel())
    assert json.loads(json.dumps(result)) == result
    assert (result["kind"], result["answer"]) == ("answer", "Job tracks it [1]")
    assert result["citations"][0]["repo_id"] == str(chat.repos[0].repo_id)
    assert result["usage"] == {
        "turns": 1,
        "tool_calls": 0,
        "input_tokens": 10,
        "output_tokens": 5,
        "stop_reason": "answered",
        "provider": "fake",
        "model": "fake-model",
    }
    asked = result_json(chat.ask("Publish", ASK), chat.last.usage, FakeChatModel())
    assert asked["kind"] == "clarification" and asked["clarifications"] == [CHOICE]
    assert asked["answer"] is None and asked["confidence"] is None
    assert asked.keys() == result.keys()


def test_logs_hold_nothing_from_the_conversation(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="app"):
        chat = _planned()
        chat.ask("Rename the plan", _keep(4), _keep())
    for private in ("urgent", "Rename", "Notifier", "notifier"):
        assert private not in caplog.text
