"""Evidence ids in, citations out: what is accepted, what is repaired, and what the model hears."""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from app.engine.agent.answer import Draft, FlowStepArguments
from app.engine.agent.citations import Grounded, ground, without_markers
from app.engine.agent.evidence import EvidenceRegistry
from app.engine.retrieval.scope import PinnedRepo

NOW = datetime(2026, 1, 1, tzinfo=UTC)
API = PinnedRepo(uuid4(), "api", "abc", NOW, "https://github.com/acme/api.git")
WEB = PinnedRepo(uuid4(), "web", "def", NOW, "https://git.example.com/web.git")


def _registry() -> EvidenceRegistry:
    evidence = EvidenceRegistry()
    evidence.add(API, "job.rb", 1, 50, "job.rb::Job.publish")  # E1
    evidence.add(API, "README.md", 3, 3)  # E2
    evidence.add(WEB, "app.ts", 10, 20)  # E3
    evidence.add(API, "mail.rb", 7, 7, shown="graph_heuristic")  # E4
    evidence.add(API, "route.rb", 4, 4, shown="graph_exact")  # E5
    return evidence


def _ground(
    text: str = "Yes [E1]", evidence: EvidenceRegistry | None = None, **more: Any
) -> Grounded:
    draft = Draft(more.pop("kind", "answer"), text, more.pop("confidence", "high"), **more)
    return ground(draft, evidence or _registry(), {API: "api", WEB: "web"})


def _step(evidence: list[str], basis: str = "code", description: str = "It runs") -> Any:
    return FlowStepArguments(description=description, evidence=evidence, basis=basis)


# --- Markers ---


@pytest.mark.parametrize(
    ("text", "expected", "lines"),
    [
        ("Saves [E1].", "Saves [1].", [(1, 50)]),
        ("Saves [E1:5-9].", "Saves [1].", [(5, 9)]),
        ("Saves [E1:L5-L9].", "Saves [1].", [(5, 9)]),
        ("Saves [E1:5].", "Saves [1].", [(5, 5)]),
        ("Saves [E2, E1:5-9].", "Saves [1][2].", [(3, 3), (5, 9)]),
        ("Saves [E2 and E1].", "Saves [1][2].", [(3, 3), (1, 50)]),
        ("Saves (E1).", "Saves [1].", [(1, 50)]),
        ("Saves `[E1]`.", "Saves [1].", [(1, 50)]),
        ("Saves [E1](job.rb#L5).", "Saves [1].", [(1, 50)]),
        ("A [E2]. B [E1]. C [E2].", "A [1]. B [2]. C [1].", [(3, 3), (1, 50)]),
        ("A [E1]. B [E1:1-50].", "A [1]. B [1].", [(1, 50)]),
        ("- [E1]: job.rb", "- [1] : job.rb", [(1, 50)]),
        ("See `params[1]` [E1]", "See `params[1]` [1]", [(1, 50)]),
        ("```ruby\nitems[1]\n```\nSaves [E1]", "```ruby\nitems[1]\n```\nSaves [1]", [(1, 50)]),
        (
            "In 2024 [2024], E2E and [docs](a.md) [E1]",
            "In 2024 [2024], E2E and [docs](a.md) [1]",
            [(1, 50)],
        ),
        ("Raises (E404) [E1]", "Raises (E404) [1]", [(1, 50)]),
        ("Uses `Box[E9]` [E1]", "Uses `Box[E9]` [1]", [(1, 50)]),
    ],
)
def test_valid_markers(text: str, expected: str, lines: list[tuple[int, int]]) -> None:
    answer, problems = _ground(text).answer, _ground(text).problems
    assert problems == () and answer.confidence == "high" and answer.limitations == ()
    assert answer.text == expected
    assert [(item.start_line, item.end_line) for item in answer.citations] == lines
    assert [item.id for item in answer.citations] == list(range(1, len(lines) + 1))


@pytest.mark.parametrize(
    ("text", "repaired", "problem"),
    [
        ("Saves [E1] and sends [E99].", "Saves [1] and sends.", "E99 does not exist"),
        ("Saves [E1, E99].", "Saves [1].", "E99 does not exist"),
        (
            "Saves [E1] fast [E1:40-60].",
            "Saves [1] fast.",
            "outside E1, which is lines 1-50 of job.rb",
        ),
        ("Saves [E1] fast [E1:9-5].", "Saves [1] fast.", "outside E1"),
        ("Saves [E1] fast [E1-E2].", "Saves [1] fast.", "cannot be read"),
        ("Saves [E1] fast [2].", "Saves [1] fast.", "[2] is not an evidence id"),
        ("Saves [E1] fast.[1][2]", "Saves [1] fast.", "[1][2] is not an evidence id"),
        ("Saves [E1] fast [2](http://made.up).", "Saves [1] fast.", "[2] is not an evidence id"),
        ("Saves [E1] from params[1].", "Saves [1] from `params[1]`.", "in backticks"),
        ("Saves [E1]\n```\nrun # [E1]\n```", "Saves [1]\n```\nrun #\n```", "inside code"),
        ("Saves [E1]\n```\nrun # [E1]", "Saves [1]\n```\nrun #", "inside code"),
    ],
)
def test_invalid_markers_are_reported_and_removed(text: str, repaired: str, problem: str) -> None:
    found = _ground(text)
    assert len(found.problems) == 1 and problem in found.problems[0]
    assert found.answer.text == repaired
    assert found.answer.confidence == "medium" and len(found.answer.citations) == 1
    assert "Some citations" in found.answer.limitations[0]


@pytest.mark.parametrize("text", ["It saves the job.", "It saves the job [E99]."])
def test_an_answer_without_citations(text: str) -> None:
    found = _ground(text)
    assert found.problems[-1].startswith("The answer cites no evidence")
    assert found.answer.text == "It saves the job." and found.answer.confidence == "low"
    assert found.answer.limitations[-1] == "No source lines back this answer."


def test_not_found_needs_no_citation() -> None:
    found = _ground("No Kafka here", kind="not_found")
    assert found.problems == () and found.answer.confidence == "high"


def test_citation_fields() -> None:
    answer = _ground("A [E1:5-9] [E3]", limitations=("Not sure about [E2]",)).answer
    first, second, third = answer.citations
    assert (first.repo_id, first.commit_sha, first.path) == (API.repo_id, "abc", "job.rb")
    assert first.symbol == "Job.publish"
    assert first.url == "https://github.com/acme/api/blob/abc/job.rb#L5-L9"
    assert second.repo_id == WEB.repo_id and second.url is None and second.symbol is None
    assert answer.limitations == ("Not sure about [3]",) and third.path == "README.md"


def test_only_a_few_problems_are_reported() -> None:
    assert len(_ground(" ".join(f"[E{n}]" for n in range(50, 90))).problems) == 8


def test_without_markers() -> None:
    assert without_markers("It saves [E1:2-3] twice (E2) [1].") == "It saves twice."


# --- Flow ---


def test_flow_steps_are_numbered_and_cited() -> None:
    flow = (_step(["E1:5-9", "[E2]"], description="Saves [E1]"), _step(["E2"]))
    found = _ground("Yes [E1]", flow=flow)
    assert found.problems == ()
    first, second = found.answer.flow
    assert (first.order, first.description, first.citations) == (1, "Saves [1]", (2, 3))
    assert (second.order, second.citations, second.basis) == (2, (3,), "code")


def test_a_step_needs_evidence() -> None:
    found = _ground(flow=(_step([]), _step(["E77"])))
    assert "Flow step 1: it has no valid evidence id." in found.problems
    assert "Flow step 2: E77 does not exist. Use only ids from the tool results." in found.problems
    assert [(step.citations, step.basis) for step in found.answer.flow] == [((), "inferred")] * 2


@pytest.mark.parametrize(
    ("ids", "claimed", "expected"),
    [
        (["E1"], "code", "code"),
        (["E1"], "graph_exact", "code"),
        (["E1"], "graph_heuristic", "graph_heuristic"),
        (["E4"], "code", "graph_heuristic"),
        (["E4"], "graph_exact", "graph_heuristic"),
        (["E1", "E4"], "code", "graph_heuristic"),
        (["E5"], "code", "graph_exact"),
        (["E5"], "graph_exact", "graph_exact"),
        (["E1", "E5"], "graph_exact", "graph_exact"),
        (["E5"], "inferred", "inferred"),
    ],
)
def test_basis_never_exceeds_the_evidence(ids: list[str], claimed: str, expected: str) -> None:
    answer = _ground(flow=(_step(ids, claimed),)).answer
    assert answer.flow[0].basis == expected
    is_firm = expected in ("code", "graph_exact")
    assert answer.confidence == ("high" if is_firm else "medium")
    assert len(answer.limitations) == (0 if is_firm else 1)


def test_reading_the_lines_later_confirms_a_guess() -> None:
    evidence = _registry()
    evidence.add(API, "mail.rb", 1, 5)
    evidence.add(API, "mail.rb", 6, 9)
    answer = _ground(evidence=evidence, flow=(_step(["E4"]),)).answer
    assert answer.flow[0].basis == "code" and answer.confidence == "high"


def test_guessed_steps_are_named() -> None:
    answer = _ground(
        flow=(_step(["E4"]), _step(["E1"]), _step(["E4"]), _step(["E1"], "inferred"))
    ).answer
    assert answer.limitations == (
        "Steps 1 and 3 rest on a link that was guessed from names.",
        "Step 4 rests on a conclusion that the code does not state.",
    )


# --- Two repos ---


def test_a_link_between_repos_with_both_sides_cited() -> None:
    found = _ground(flow=(_step(["E3"]), _step(["E3", "E1"], "inferred"), _step(["E1"])))
    assert found.problems == ()
    assert [step.basis for step in found.answer.flow] == ["code", "inferred", "code"]
    assert found.answer.confidence == "medium"


def test_a_link_between_repos_must_be_inferred() -> None:
    found = _ground(flow=(_step(["E3", "E1"]),))
    assert found.problems == ("Flow step 1 connects two repos, so its basis must be inferred.",)
    assert found.answer.flow[0].basis == "inferred"


def test_a_link_between_repos_needs_both_sides() -> None:
    found = _ground(flow=(_step(["E3"]), _step(["E1"], "inferred")))
    assert len(found.problems) == 1 and "moves between web and api" in found.problems[0]
    assert found.answer.flow[1].basis == "inferred"
    assert "step 2 is not shown on both sides" in found.answer.limitations[0]
