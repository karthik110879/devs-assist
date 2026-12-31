"""Answer evaluation: runs that stop and go on, checks, grades, the judge, and the report."""

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from fake_llm import FakeChatModel, text_reply, tool_reply
from retrieval_world import World, fixture_files
from test_agent_loop import GREP, NOT_FOUND, READ, SUBMIT, Script

from app.connectors.llm.base import LLMQuotaExhausted, LLMUnavailable
from app.engine.agent import Budget
from app.engine.embed.errors import EmbeddingError
from evals import answers
from evals.answer_report import render_answers, score_rows
from evals.answers import AGENT, NO_VECTORS, ONE_SHOT, AnswerRun, Limits, RunResults
from evals.dataset import Dataset, Question
from evals.judge import JUDGE_SYSTEM, judge
from evals.metrics import (
    AnswerGrade,
    FactGrade,
    answer_id,
    load_grades,
    save_grades,
    score_answer,
    unknown_paths,
)
from evals.pinned import EvalError
from evals.run import _parser, judge_answers

COMMIT = "a" * 40
JOB = "app/models/job.rb"
FILES = fixture_files("rails_app")
FACT = {"text": "Publishing calls track", "evidence": f"{JOB}:8-10"}
LOCATE = {
    "id": "job-1",
    "kind": "locate",
    "question": "How is a job published?",
    "expected": [JOB],
    "facts": [FACT],
}
UNANSWERABLE = {
    "id": "job-2",
    "kind": "unanswerable",
    "question": "Which queue sends invoices?",
    "expected": [],
    "facts": [FACT],
}
FOLLOW_UP = {**LOCATE, "id": "job-3", "kind": "follow_up", "previous": "What is a job?"}
PLAN = {**LOCATE, "id": "job-4", "kind": "plan", "question": "Add a publish date"}
# In a run, E1 is the first search hit.
HIT = "app/controllers/jobs_controller.rb"
ASKED = {**LOCATE, "expected": [HIT], "facts": [{**FACT, "evidence": f"{HIT}:34-36"}]}
LIMITS = Limits(Budget(requests=6), Budget(requests=10))
GOOD = AnswerGrade("job-1", AGENT, "", "draft", (FactGrade("covered", "It says so"),))


def _dataset(*questions: dict[str, Any]) -> Dataset:
    return Dataset(
        name="rails_app",
        repo={"git_url": "https://example.com/rails_app.git", "branch": "", "commit": COMMIT},
        questions=questions,
    )


class Lab:
    """One ingested repo, and a folder that keeps results between runs."""

    def __init__(self, folder: Path, *questions: dict[str, Any]) -> None:
        self.folder = folder
        self.dataset = _dataset(*(questions or (ASKED, UNANSWERABLE)))
        self.world = World()
        pinned = asyncio.run(self.world.add("rails_app", FILES))
        self.world.pool.repositories[pinned.repo_id]["commit_sha"] = COMMIT
        self.left: int | None = None
        self.limits = LIMITS
        self.model = FakeChatModel()

    def run(self, *script: Script, **options: Any) -> RunResults:
        self.model = FakeChatModel(*script, model=options.pop("model", "fake-model"))

        async def requests_left() -> int | None:
            return self.left

        run = AnswerRun(
            self.world.pool,
            self.world.driver,
            self.world.database,
            self.model,
            self.limits,
            requests_left=requests_left,
            directory=self.folder,
            say=lambda _text: None,
            **{**self.world.search_options, **options.pop("search", {})},
        )
        return asyncio.run(run.run([self.dataset], **{"name": "test", "modes": [AGENT], **options}))

    def saved(self, name: str) -> dict[str, Any]:
        return json.loads((self.folder / "test" / f"{name}.json").read_text(encoding="utf-8"))

    def report(self, results: RunResults, *grades: AnswerGrade) -> str:
        rows = score_rows(results, {(item.question, item.mode): item for item in grades})
        return render_answers([self.dataset], results, rows, "test")


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


def _grade(results: RunResults, name: str, *verdicts: str) -> AnswerGrade:
    question, _, mode = name.partition(".")
    text = results.records[name]["result"]["answer"]
    facts = tuple(FactGrade(verdict, "Because") for verdict in verdicts)
    return AnswerGrade(question, mode, answer_id(text), "hand", facts)


# --- Running ---


def test_each_answer_is_saved_with_its_trace(lab: Lab) -> None:
    results = lab.run(READ, SUBMIT, GREP, NOT_FOUND)

    assert results.stopped is None
    assert list(results.records) == ["job-1.agent", "job-2.agent"]
    record = lab.saved("job-1.agent")
    assert record == results.records["job-1.agent"]
    assert (record["status"], record["commit"]) == ("completed", COMMIT)
    assert record["result"]["citations"][0]["path"] == HIT
    assert record["steps"][-1]["tool"] == "read_code"
    first = record["requests"][0]
    assert first["calls"] == [{"name": "read_code", "arguments": {"symbols": ["Job"]}}]
    assert (first["outcome"], first["input_tokens"]) == ("tool_calls", 10)


def test_a_saved_run_holds_no_source_or_prompts(lab: Lab) -> None:
    lab.run(READ, SUBMIT, GREP, NOT_FOUND)
    saved = "".join(path.read_text(encoding="utf-8") for path in lab.folder.rglob("*.json"))

    assert "before_save" not in saved
    assert "You answer" not in saved


def test_finished_questions_are_not_asked_again(lab: Lab) -> None:
    first = lab.run(SUBMIT, limit=1)
    assert list(first.records) == ["job-1.agent"]
    assert "--limit" in str(first.stopped)

    second = lab.run(GREP, NOT_FOUND)
    assert list(second.records) == ["job-1.agent", "job-2.agent"]
    assert second.stopped is None

    lab.run()
    assert lab.model.requests == []


@pytest.mark.parametrize("error", [LLMQuotaExhausted("used up"), LLMUnavailable("down")])
def test_a_provider_failure_stops_the_run_and_is_asked_again(lab: Lab, error: Any) -> None:
    stopped = lab.run(error)
    assert "job-1.agent failed" in str(stopped.stopped)
    assert stopped.records == {}
    record = lab.saved("job-1.agent")
    assert record["status"] == "failed" and "result" not in record
    assert record["failures"][0]["requests"][0]["outcome"] == type(error).__name__

    again = lab.run(SUBMIT, questions=["job-1"])
    assert again.stopped is None
    assert len(again.records["job-1.agent"]["failures"]) == 1


@pytest.mark.parametrize(("left", "asked"), [(5, 0), (6, 1), (None, 1)])
def test_a_question_starts_only_if_its_requests_are_left(
    lab: Lab, left: int | None, asked: int
) -> None:
    lab.left = left
    results = lab.run(SUBMIT, questions=["job-1"])

    assert len(lab.model.requests) == asked
    assert ("quota resets" in str(results.stopped)) is (asked == 0)


@pytest.mark.parametrize(
    ("question", "mode", "needed"),
    [
        (LOCATE, AGENT, 6),
        (LOCATE, ONE_SHOT, 1),
        (PLAN, AGENT, 10),
        (PLAN, NO_VECTORS, 10),
        (FOLLOW_UP, AGENT, 12),
        (FOLLOW_UP, ONE_SHOT, 1),
    ],
)
def test_requests_a_question_can_take(question: dict[str, Any], mode: str, needed: int) -> None:
    task = answers.Task(_dataset(question), None, Question(**question), mode)  # type: ignore[arg-type]
    assert LIMITS.requests_for(task) == needed


def test_other_settings_need_another_name(lab: Lab) -> None:
    lab.run(SUBMIT, limit=1)

    with pytest.raises(EvalError, match=r"other settings \(model\)"):
        lab.run(model="other-model")
    lab.limits = Limits(Budget(requests=7), LIMITS.plan)
    with pytest.raises(EvalError, match="answer_limits"):
        lab.run()
    assert lab.run(GREP, NOT_FOUND, name="second", questions=["job-2"]).stopped is None


def test_a_changed_prompt_needs_another_name(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    lab.run(SUBMIT, limit=1)
    monkeypatch.setattr(answers.prompts, "PLANNING_GUIDE", "Plan better.")

    with pytest.raises(EvalError, match="prompts_and_tools"):
        lab.run()


def test_an_unknown_question_is_rejected(lab: Lab) -> None:
    with pytest.raises(EvalError, match="no question job-9"):
        lab.run(questions=["job-1", "job-9"])


def test_a_follow_up_is_asked_after_its_question(tmp_path: Path) -> None:
    lab = Lab(tmp_path, FOLLOW_UP)
    record = lab.run(READ, SUBMIT, SUBMIT).records["job-3.agent"]

    assert "What is a job?" in lab.model.requests[0][1][0].text
    follow_up = lab.model.requests[2][1][0].text
    assert "What is a job?" in follow_up and "How is a job published?" in follow_up
    assert (len(record["earlier_requests"]), len(record["requests"])) == (2, 1)
    assert record["result"]["usage"]["turns"] == 1


# --- The two baselines ---


def test_one_shot_gets_code_and_one_request(lab: Lab) -> None:
    results = lab.run(SUBMIT, modes=[ONE_SHOT], questions=["job-1"])

    ((_, messages, tools),) = lab.model.requests
    assert [tool.name for tool in tools] == ["submit_answer"]
    assert "How is a job published?" in messages[0].text and "def publish!" in messages[0].text
    result = results.records["job-1.one-shot"]["result"]
    assert result["kind"] == "answer" and result["usage"]["turns"] == 1
    assert len(result["citations"]) == 1


@pytest.mark.parametrize(
    "reply",
    [
        text_reply("Job does it."),
        tool_reply(("submit_answer", {"kind": "wrong", "answer": "Job does it."})),
    ],
)
def test_one_shot_keeps_a_malformed_answer(lab: Lab, reply: Any) -> None:
    results = lab.run(reply, modes=[ONE_SHOT], questions=["job-1"])
    assert "Job does it." in results.records["job-1.one-shot"]["result"]["answer"]


def test_a_failed_one_shot_request_is_not_a_result(lab: Lab) -> None:
    results = lab.run(LLMUnavailable("down"), modes=[ONE_SHOT], questions=["job-1"])
    assert results.records == {} and "LLMUnavailable" in str(results.stopped)


def test_no_vectors_never_embeds_the_query(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    embedded: list[str] = []
    embed = lab.world.embedder.embed_texts

    def spy(texts: list[str]) -> list[list[float]]:
        embedded.extend(texts)
        return embed(texts)

    monkeypatch.setattr(lab.world.embedder, "embed_texts", spy)
    search = tool_reply(("search_code", {"query": "publish a job"}))
    lab.run(search, SUBMIT, modes=[NO_VECTORS], questions=["job-1"])
    assert embedded == []
    lab.run(search, SUBMIT, modes=[AGENT], questions=["job-1"])
    assert embedded


def test_the_embedding_model_must_load(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: Any) -> None:
        raise EmbeddingError("no model")

    monkeypatch.setattr(answers, "load_embedder", broken)
    with pytest.raises(EvalError, match="embedding model"):
        lab.run(search={"embedder": None})
    assert lab.model.requests == []


# --- Checks in code ---


def _result(answer: str = "", **changes: Any) -> dict[str, Any]:
    return {"kind": "answer", "answer": answer, "citations": [], "plan": None, **changes}


def _citation(start: int, end: int, path: str = JOB, commit: str = COMMIT) -> dict[str, Any]:
    return {"path": path, "start_line": start, "end_line": end, "commit_sha": commit}


def _score(result: dict[str, Any], question: dict[str, Any] = LOCATE) -> Any:
    counts = {path: len(text.splitlines()) for path, text in FILES.items()}
    return score_answer(Question(**question), result, counts, frozenset(counts), COMMIT)


@pytest.mark.parametrize(
    ("citation", "valid", "fact_lines"),
    [
        (_citation(8, 10), 1, 1.0),
        (_citation(10, 12), 1, 1.0),
        (_citation(11, 12), 1, 0.0),
        (_citation(8, 9999), 0, 0.0),
        (_citation(0, 9), 0, 0.0),
        (_citation(9, 8), 0, 0.0),
        (_citation(8, 10, path="app/models/none.rb"), 0, 0.0),
        (_citation(8, 10, commit="b" * 40), 0, 0.0),
    ],
)
def test_citations_must_be_real_lines(
    citation: dict[str, Any], valid: int, fact_lines: float
) -> None:
    score = _score(_result(citations=[citation]))
    assert (score.citations, score.valid_citations, score.fact_lines) == (1, valid, fact_lines)
    assert score.files == float(valid)


def test_a_plan_counts_the_files_it_names() -> None:
    new = {"path": "app/models/date.rb", "action": "create"}
    plan = {"steps": [{"files": [new]}], "impact": [{"path": JOB}]}
    score = _score(_result("Add app/models/date.rb and app/models/other.rb", plan=plan), PLAN)
    assert score.files == 1.0
    assert score.unknown_paths == ("app/models/other.rb",)


@pytest.mark.parametrize(
    ("kind", "text", "handled"),
    [
        ("not_found", "Nothing sends invoices.", True),
        ("not_found", "Not in app/jobs/invoice_job.rb", False),
        ("answer", "It is Sidekiq.", False),
    ],
)
def test_unanswerable_questions(kind: str, text: str, handled: bool) -> None:
    score = _score(_result(text, kind=kind), UNANSWERABLE)
    assert (score.is_handled, score.files, score.fact_lines) == (handled, None, None)


@pytest.mark.parametrize(
    ("text", "unknown"),
    [
        ("See `app/models/job.rb`.", ()),
        ("See models/job.rb, or ./app/models/job.rb:8.", ()),
        ("See app/models/jobs.rb and app/models/jobs.rb", ("app/models/jobs.rb",)),
        ("Read https://example.com/docs/page.html", ()),
        ("```ruby\nrequire 'a/b.rb'\n```\nDone", ()),
        ("Files like app/**/*.rb and and/or, 1/2.5", ()),
        ("GET /api/v1/jobs", ()),
    ],
)
def test_paths_that_do_not_exist(text: str, unknown: tuple[str, ...]) -> None:
    assert unknown_paths(text, FILES) == unknown


# --- Grades ---


def test_grades_survive_a_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "run" / "grades.toml"
    assert load_grades(path) == {}
    reason = 'It says "job"\nand C:\\jobs, ünïcode \x7f'
    grade = AnswerGrade("job-1", AGENT, "abc", "hand", (FactGrade("contradicted", reason),))
    save_grades(path, {("job-1", AGENT): grade})

    ((key, loaded),) = load_grades(path).items()
    assert key == ("job-1", AGENT) and loaded.contradicted == 1 and loaded.covered == 0
    assert loaded.facts[0].reason == reason.replace("\x7f", "")


@pytest.mark.parametrize(
    "change", [("covered", "good"), ("draft", "me"), ("facts", "fact"), ('"', "")]
)
def test_a_broken_grades_file_is_reported(tmp_path: Path, change: tuple[str, str]) -> None:
    path = tmp_path / "grades.toml"
    save_grades(path, {("job-1", AGENT): GOOD})
    text = path.read_text(encoding="utf-8").partition("\n")[2]
    path.write_text(text.replace(*change), encoding="utf-8")

    with pytest.raises(EvalError, match=r"grades\.toml"):
        load_grades(path)


def test_a_grade_counts_only_for_its_answer(lab: Lab) -> None:
    results = lab.run(SUBMIT, limit=1)
    fresh = _grade(results, "job-1.agent", "covered")
    stale = AnswerGrade("job-1", AGENT, "other", "hand", fresh.facts)

    assert score_rows(results, {("job-1", AGENT): fresh})[0].grade == fresh
    assert score_rows(results, {("job-1", AGENT): stale})[0].grade is None
    short = AnswerGrade("job-1", AGENT, fresh.answer, "hand", ())
    with pytest.raises(EvalError, match="1 facts"):
        score_rows(results, {("job-1", AGENT): short})


# --- The judge ---


def _verdicts(*numbers: int) -> Any:
    grades = [{"number": item, "grade": "covered", "reason": "Said"} for item in numbers]
    return tool_reply(("submit_grades", {"grades": grades}))


def _judge(reply: Any, mode: str = AGENT) -> tuple[AnswerGrade | None, FakeChatModel]:
    model = FakeChatModel(reply)
    question = Question(**{**LOCATE, "facts": [FACT, {**FACT, "text": "Sync does nothing"}]})
    return asyncio.run(judge(model, question, mode, "Job tracks it [1]")), model


def test_the_judge_grades_every_fact_without_the_mode() -> None:
    grade, model = _judge(_verdicts(2, 1), mode=ONE_SHOT)

    assert grade is not None and (grade.covered, grade.by) == (2, "judge")
    assert grade.answer == answer_id("Job tracks it [1]")
    ((system, messages, _),) = model.requests
    assert system == JUDGE_SYSTEM
    assert "1. Publishing calls track\n2. Sync does nothing" in messages[0].text
    assert ONE_SHOT not in messages[0].text


@pytest.mark.parametrize(
    "reply",
    [
        _verdicts(1),
        _verdicts(1, 1),
        _verdicts(1, 2, 3),
        text_reply("All fine"),
        tool_reply(("submit_grades", {"grades": "all"})),
    ],
)
def test_an_unusable_judgement_grades_nothing(reply: Any) -> None:
    assert _judge(reply)[0] is None


def _judge_all(results: RunResults, path: Path, left: int, *script: Any) -> FakeChatModel:
    model = FakeChatModel(*script)

    async def requests_left() -> int:
        return left

    asyncio.run(judge_answers(results, path, model, requests_left))
    return model


def test_the_judge_fills_only_what_is_missing(lab: Lab, tmp_path: Path) -> None:
    results = lab.run(SUBMIT, GREP, NOT_FOUND)
    path = tmp_path / "grades.toml"
    by_hand = _grade(results, "job-1.agent", "missing")
    save_grades(path, {("job-1", AGENT): by_hand})

    assert _judge_all(results, path, 0).requests == []
    _judge_all(results, path, 5, LLMUnavailable("down"))
    assert len(load_grades(path)) == 1
    assert len(_judge_all(results, path, 5, _verdicts(1)).requests) == 1
    grades = load_grades(path)
    assert grades["job-1", AGENT] == by_hand
    assert grades["job-2", AGENT].by == "judge"


@pytest.mark.parametrize(("by", "asked"), [("hand", 0), ("draft", 1), ("judge", 1)])
def test_an_outdated_hand_grade_is_kept(
    lab: Lab, tmp_path: Path, capsys: pytest.CaptureFixture[str], by: Any, asked: int
) -> None:
    results = lab.run(SUBMIT, limit=1)
    path = tmp_path / "grades.toml"
    old = AnswerGrade("job-1", AGENT, "earlier", by, (FactGrade("covered", "It said so"),))
    save_grades(path, {("job-1", AGENT): old})

    assert len(_judge_all(results, path, 5, _verdicts(1)).requests) == asked
    assert (load_grades(path)["job-1", AGENT] == old) is (by == "hand")
    assert ("job-1.agent is outdated" in capsys.readouterr().err) is (by == "hand")
    assert "| outdated |" in lab.report(results, old)


# --- The report ---


def _status(report: str, target: str) -> str:
    row = next(line for line in report.splitlines() if line.startswith(f"| {target}"))
    return row.split(" | ")[1]


TARGETS = ("All citations", "At least 80% of facts", "At least 80% of expected", "Every", "More")


def _statuses(report: str) -> list[str]:
    return [_status(report, target) for target in TARGETS]


def _both(lab: Lab) -> RunResults:
    return lab.run(READ, SUBMIT, SUBMIT, GREP, NOT_FOUND, NOT_FOUND, modes=[AGENT, ONE_SHOT])


def test_targets_are_met_only_by_the_full_set(lab: Lab) -> None:
    results = _both(lab)
    good = [_grade(results, f"{item}.agent", "covered") for item in ("job-1", "job-2")]
    poor = [_grade(results, f"{item}.one-shot", "missing") for item in ("job-1", "job-2")]

    assert _statuses(lab.report(results, *good, *poor)) == ["met"] * 5
    assert _statuses(lab.report(results, *good)) == ["met"] * 4 + ["not measured"]
    assert _statuses(lab.report(results)) == ["met", "not measured", "met", "met", "not measured"]
    assert _status(lab.report(results, *poor, good[0]), "At least 80% of facts") == "not measured"


def test_a_tie_with_one_shot_is_a_miss(lab: Lab) -> None:
    results = _both(lab)
    grades = [_grade(results, name, "covered") for name in results.records]
    assert _status(lab.report(results, *grades), "More facts") == "missed"


def test_a_sample_shows_values_but_meets_nothing(lab: Lab) -> None:
    results = lab.run(READ, SUBMIT, limit=1)
    report = lab.report(results, _grade(results, "job-1.agent", "covered"))

    assert _statuses(report) == ["not measured"] * 5
    assert "| not measured | 100% | 1 of 2 |" in report
    assert "The agent answered 1 of 2 questions" in report


def test_one_wrong_citation_is_enough_to_miss(lab: Lab) -> None:
    results = lab.run(READ, SUBMIT, limit=1)
    results.records["job-1.agent"]["result"]["citations"][0]["end_line"] = 9999
    assert _status(lab.report(results), "All citations") == "missed"


def test_the_report_names_the_setup_and_no_source(lab: Lab) -> None:
    results = _both(lab)
    report = lab.report(results, _grade(results, "job-1.agent", "covered"))

    assert "fake `fake-model`" in report and COMMIT in report
    assert "Answer limits: 6 requests" in report and "Plan limits: 10 requests" in report
    assert "Facts graded by: hand" in report
    assert "on the 2 questions it shares with one-shot" in report
    assert "Job tracks it" not in report and "Because" not in report
    lines: Sequence[str] = [line.strip() for text in FILES.values() for line in text.splitlines()]
    assert not [line for line in lines if len(line) > 10 and line in report]


def test_an_empty_run_still_has_a_report(lab: Lab) -> None:
    lab.left = 0
    report = lab.report(lab.run())
    assert "Nothing is finished yet." in report
    assert _statuses(report) == ["not measured"] * 5


def test_a_report_alone_asks_nothing(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    first = lab.run(SUBMIT, limit=1)
    monkeypatch.setattr(answers.prompts, "PLANNING_GUIDE", "Plan better.")
    again = lab.run(report_only=True, model="other-model", search={"embedder": None})

    assert lab.model.requests == []
    assert (again.records, again.setup, again.stopped) == (first.records, first.setup, None)
    assert "The agent answered 1 of 2 questions" in lab.report(again)


def test_a_report_needs_a_saved_run(lab: Lab) -> None:
    with pytest.raises(EvalError, match="no saved run other"):
        lab.run(name="other", report_only=True)
    assert not (lab.folder / "other").exists()


# --- Options ---


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--retrieval", "--answers"],
        ["--answers", "--limit", "0"],
        ["--answers", "--name", "../other"],
        ["--answers", "--modes", "magic"],
        ["--answers", "--judge", "--report-only"],
    ],
)
def test_wrong_options_are_rejected(arguments: list[str]) -> None:
    with pytest.raises(SystemExit):
        _parser().parse_args(arguments)


def test_answer_options() -> None:
    args = _parser().parse_args(["--answers", "--modes", AGENT, ONE_SHOT, "--limit", "2"])
    assert (args.modes, args.limit, args.name, args.judge) == (
        [AGENT, ONE_SHOT],
        2,
        "default",
        False,
    )
    assert _parser().parse_args(["--answers"]).modes == [AGENT, ONE_SHOT, NO_VECTORS]
