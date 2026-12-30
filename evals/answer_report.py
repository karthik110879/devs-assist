"""Write answer scores as Markdown. Reports hold ids and numbers, never source or answer text."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from statistics import fmean, median
from typing import Any

from evals.answers import AGENT, NO_VECTORS, ONE_SHOT, RunResults, Task
from evals.dataset import Dataset
from evals.metrics import AnswerGrade, AnswerScore, answer_id, score_answer
from evals.pinned import EvalError
from evals.report import table

SHARE_TARGET = 0.8
MET, MISSED, NOT_MEASURED = "met", "missed", "not measured"


@dataclass(frozen=True)
class Row:
    """One finished question in one mode. `grade` is None until someone has graded it."""

    task: Task
    record: dict[str, Any]
    score: AnswerScore
    grade: AnswerGrade | None
    is_outdated: bool
    """There is a grade, but of an earlier answer."""

    @property
    def usage(self) -> dict[str, Any]:
        return self.record["result"]["usage"]


def score_rows(results: RunResults, grades: Mapping[tuple[str, str], AnswerGrade]) -> list[Row]:
    """Score what is finished. A grade of an older answer to the same question does not count."""
    rows = []
    for task in results.tasks:
        record = results.records.get(task.name)
        if record is None:
            continue
        files = results.files[task.dataset.name]
        found = record["result"]
        grade = grades.get((task.question.id, task.mode))
        is_outdated = grade is not None and grade.answer != answer_id(found["answer"])
        if is_outdated:
            grade = None
        if grade is not None and len(grade.facts) != len(task.question.facts):
            raise EvalError(f"The grade of {task.name} must have {len(task.question.facts)} facts")
        score = score_answer(
            task.question, found, files.line_counts, files.paths, task.dataset.repo.commit
        )
        rows.append(Row(task, record, score, grade, is_outdated))
    return rows


def render_answers(
    datasets: Sequence[Dataset], results: RunResults, rows: Sequence[Row], name: str
) -> str:
    total = sum(len(dataset.questions) for dataset in datasets)
    modes = list(dict.fromkeys(row.task.mode for row in rows))
    agent = [row for row in rows if row.task.mode == AGENT]
    lines = [
        "# Answer report",
        "",
        f"Run `{name}`. The agent answered {len(agent)} of {total} questions.",
        "",
        "## Targets",
        "",
        "A target is only `met` when every question was asked and graded. One failure is enough to "
        "miss a target that allows none.",
        "",
        *table(["Target", "Status", "So far", "Questions"], _targets(datasets, rows)),
        "",
        "## By mode",
        "",
        *_summary(rows, "Mode", lambda row: row.task.mode),
        "",
        "Modes may cover different questions. The next section compares them on the same ones.",
        "",
        "## Comparisons",
        "",
        *_comparisons(rows),
        "",
        "## By kind",
        "",
        *(
            line
            for mode in modes
            for line in [
                f"### {mode}",
                "",
                *_summary(
                    [row for row in rows if row.task.mode == mode],
                    "Kind",
                    lambda row: row.task.question.kind,
                ),
                "",
            ]
        ),
        "## By question",
        "",
        *_by_question(rows),
        "",
        "- **Facts**: covered of all facts that the question expects.",
        "- **Fact lines**: share of the lines that prove those facts and were cited.",
        "- **Files**: share of the expected files that were cited, or named in a plan.",
        "- **Unknown paths**: file paths in the answer that the repo does not have.",
        "- **No reply**: requests that did not return in time.",
        "",
        "## Setup",
        "",
        *_setup(results, rows, datasets),
        "",
    ]
    return "\n".join(lines)


# --- Targets ---


def _targets(datasets: Sequence[Dataset], rows: Sequence[Row]) -> list[list[str]]:
    questions = [item for dataset in datasets for item in dataset.questions]
    agent = [row for row in rows if row.task.mode == AGENT]
    graded = [row for row in agent if row.grade]
    with_files = [row for row in agent if row.score.files is not None]
    unanswerable = [row for row in agent if row.task.question.kind == "unanswerable"]
    all_files = [item for item in questions if item.expected]
    all_unanswerable = [item for item in questions if item.kind == "unanswerable"]
    cited = sum(row.score.citations for row in agent)
    valid = sum(row.score.valid_citations for row in agent)
    handled = sum(row.score.is_handled for row in unanswerable)
    pairs = [
        (first, second)
        for first, second in _pairs(rows, AGENT, ONE_SHOT)
        if first.grade and second.grade
    ]
    facts, files = _fact_share(graded), _mean(row.score.files for row in with_files)
    ours, theirs = (_fact_share([pair[side] for pair in pairs]) for side in (0, 1))
    return [
        [
            "All citations are real lines of the pinned commit",
            _all_status(valid == cited, len(agent) == len(questions)),
            f"{valid} of {cited}",
            _count(agent, questions),
        ],
        [
            "At least 80% of facts covered",
            _share_status(facts, len(graded) == len(questions)),
            _percent(facts),
            _count(graded, questions),
        ],
        [
            "At least 80% of expected files cited or planned",
            _share_status(files, len(agent) == len(questions)),
            _percent(files),
            _count(with_files, all_files),
        ],
        [
            "Every unanswerable question handled without invented code",
            _all_status(handled == len(unanswerable), len(agent) == len(questions)),
            f"{handled} of {len(unanswerable)}",
            _count(unanswerable, all_unanswerable),
        ],
        [
            "More facts covered than one-shot RAG",
            NOT_MEASURED
            if len(pairs) < len(questions) or ours is None or theirs is None
            else (MET if ours > theirs else MISSED),
            f"{_percent(ours)} against {_percent(theirs)}" if pairs else "–",
            _count(pairs, questions),
        ],
    ]


def _all_status(is_clean: bool, is_complete: bool) -> str:
    return MISSED if not is_clean else MET if is_complete else NOT_MEASURED


def _share_status(share: float | None, is_complete: bool) -> str:
    if share is None or not is_complete:
        return NOT_MEASURED
    return MET if share >= SHARE_TARGET else MISSED


# --- Tables ---


def _summary(rows: Sequence[Row], title: str, group: Callable[[Row], str]) -> list[str]:
    groups: dict[str, list[Row]] = {}
    for row in rows:
        groups.setdefault(group(row), []).append(row)
    if not groups:
        return ["Nothing is finished yet."]
    header = [title, "Questions", "Facts", "Fact lines", "Files", "Median time", "Requests"]
    return table(
        [*header, "Tokens"],
        [[name, str(len(found)), *_numbers(found)] for name, found in groups.items()],
    )


def _numbers(rows: Sequence[Row]) -> list[str]:
    return [
        _percent(_fact_share([row for row in rows if row.grade])),
        _percent(_mean(row.score.fact_lines for row in rows)),
        _percent(_mean(row.score.files for row in rows)),
        f"{median(row.record['seconds'] for row in rows):.0f} s",
        f"{fmean(row.usage['turns'] for row in rows):.1f}",
        f"{fmean(_tokens(row) for row in rows):,.0f}",
    ]


def _comparisons(rows: Sequence[Row]) -> list[str]:
    lines: list[str] = []
    for other in (ONE_SHOT, NO_VECTORS):
        pairs = _pairs(rows, AGENT, other)
        if not pairs:
            lines.append(f"- {AGENT} and {other}: no question was asked in both.")
            continue
        for position, mode in enumerate((AGENT, other)):
            same = [pair[position] for pair in pairs]
            facts, fact_lines, files, *_ = _numbers(same)
            lines.append(
                f"- {mode}, on the {len(pairs)} questions it shares with "
                f"{other if position == 0 else AGENT}: facts {facts}, fact lines {fact_lines}, "
                f"files {files}."
            )
    return lines


def _by_question(rows: Sequence[Row]) -> list[str]:
    header = ["Question", "Mode", "Result", "Confidence", "Facts", "Contradicted", "Fact lines"]
    header += ["Files", "Citations", "Unknown paths", "Time", "Requests", "No reply", "Tokens"]
    found = []
    for row in rows:
        grade, score, result = row.grade, row.score, row.record["result"]
        asked = row.record["requests"]
        found.append(
            [
                row.task.question.id,
                row.task.mode,
                f"{result['kind']}, {result['usage']['stop_reason']}",
                result["confidence"] or "–",
                _facts(row),
                str(grade.contradicted) if grade else "–",
                _percent(score.fact_lines),
                _percent(score.files),
                f"{score.valid_citations} of {score.citations}",
                str(len(score.unknown_paths)),
                f"{row.record['seconds']:.0f} s",
                str(row.usage["turns"]),
                str(sum(item["outcome"] == "no reply in time" for item in asked)),
                f"{_tokens(row):,}",
            ]
        )
    return table(header, found)


def _facts(row: Row) -> str:
    if row.grade:
        return f"{row.grade.covered} of {len(row.grade.facts)}"
    return "outdated" if row.is_outdated else "not graded"


def _setup(results: RunResults, rows: Sequence[Row], datasets: Sequence[Dataset]) -> list[str]:
    setup = results.setup
    used = {row.task.dataset.name for row in rows}
    graders = sorted({row.grade.by for row in rows if row.grade})

    def limits(key: str) -> str:
        found = setup[key]
        return (
            f"{found['requests']} requests, {found['tool_calls']} tool calls, "
            f"{found['seconds']:.0f} s, {found['review_rounds']} reviews"
        )

    return [
        *table(
            ["Repo", "Tag", "Commit"],
            [
                [item.repo.git_url, item.repo.branch, f"`{item.repo.commit}`"]
                for item in datasets
                if item.name in used
            ],
        ),
        "",
        f"- Model: {setup['provider']} `{setup['model']}`, reasoning effort "
        f"{setup['reasoning_effort'] or 'default'}",
        f"- Answer limits: {limits('answer_limits')}",
        f"- Plan limits: {limits('plan_limits')}",
        f"- Prompts and tools: `{setup['prompts_and_tools']}`",
        f"- Embedding model: `{setup['embedding_model']}`, index version {setup['index_version']}",
        f"- Facts graded by: {', '.join(graders) or 'nobody yet'}. A `draft` was not reviewed by a "
        "person yet.",
    ]


def _pairs(rows: Sequence[Row], one: str, other: str) -> list[tuple[Row, Row]]:
    by_key = {(row.task.question.id, row.task.mode): row for row in rows}
    return [
        (row, by_key[row.task.question.id, other])
        for row in rows
        if row.task.mode == one and (row.task.question.id, other) in by_key
    ]


def _fact_share(rows: Sequence[Row]) -> float | None:
    """The share of all facts, so a question with more facts counts for more."""
    grades = [row.grade for row in rows if row.grade]
    facts = sum(len(grade.facts) for grade in grades)
    return sum(grade.covered for grade in grades) / facts if facts else None


def _mean(values: Any) -> float | None:
    found = [value for value in values if value is not None]
    return fmean(found) if found else None


def _percent(value: float | None) -> str:
    return "–" if value is None else f"{value:.0%}"


def _count(part: Sequence[Any], whole: Sequence[Any]) -> str:
    return f"{len(part)} of {len(whole)}"


def _tokens(row: Row) -> int:
    return row.usage["input_tokens"] + row.usage["output_tokens"]
