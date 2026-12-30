"""Score search hits, and answers, against what a question expects."""

import hashlib
import json
import re
import tomllib
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean
from typing import Any, Literal, get_args

from evals.dataset import Question
from evals.pinned import EvalError

TOP = 10
Verdict = Literal["covered", "missing", "contradicted"]
Grader = Literal["hand", "draft", "judge"]
"""`draft` is a grade by an assistant that no person has reviewed yet."""

_FENCED = re.compile(r"^[ \t]*(`{3,}|~{3,}).*?^[ \t]*\1[ \t]*$", re.MULTILINE | re.DOTALL)
_LINK = re.compile(r"\w+://\S+")
_PATH = re.compile(
    r"(?<![\w./@*{-])(?:[\w.@()\[\]-]+/)+[\w.@()\[\]-]*\w\.[a-zA-Z]\w{0,5}(?![\w/*])"
)


@dataclass(frozen=True)
class Hit:
    """`name` is `path::Symbol`, or the path for a whole file."""

    name: str
    path: str


@dataclass(frozen=True)
class Score:
    recall: float
    reciprocal_rank: float
    file_recall: float
    missed: tuple[str, ...]


def matches(expected: str, hit: Hit) -> bool:
    """A file accepts any hit inside it. A symbol accepts itself or a symbol inside it."""
    if "::" not in expected:
        return hit.path == expected
    return hit.name == expected or hit.name.startswith((f"{expected}.", f"{expected}::"))


def score(expected: Sequence[str], hits: Sequence[Hit]) -> Score:
    if not expected:
        raise ValueError("A question with nothing expected cannot be scored")
    top = hits[:TOP]
    missed = tuple(item for item in expected if not any(matches(item, hit) for hit in top))
    first = next(
        (rank for rank, hit in enumerate(top, 1) if any(matches(item, hit) for item in expected)),
        None,
    )
    files = {item.partition("::")[0] for item in expected}
    return Score(
        recall=1 - len(missed) / len(expected),
        reciprocal_rank=1 / first if first else 0.0,
        file_recall=len(files & {hit.path for hit in top}) / len(files),
        missed=missed,
    )


def average(scores: Iterable[Score]) -> tuple[float, float, float]:
    """Return mean recall, MRR, and mean file recall. Every question counts the same."""
    found = list(scores)
    return (
        fmean(item.recall for item in found),
        fmean(item.reciprocal_rank for item in found),
        fmean(item.file_recall for item in found),
    )


# --- Answers ---


@dataclass(frozen=True)
class AnswerScore:
    """What code can check. Shares are None for a question that expects no files."""

    citations: int
    valid_citations: int
    fact_lines: float | None
    """Share of the facts whose lines were cited, at least in part."""
    files: float | None
    """Share of the expected files that were cited, or named in a plan."""
    unknown_paths: tuple[str, ...]
    is_handled: bool
    """For an unanswerable question: it was not found, and no file was made up."""


def score_answer(
    question: Question,
    result: Mapping[str, Any],
    line_counts: Mapping[str, int],
    paths: Collection[str],
    commit: str,
) -> AnswerScore:
    """Check a saved result against the files of its repo."""
    cited = result["citations"]
    valid = [
        item
        for item in cited
        if item["commit_sha"] == commit
        and 1 <= item["start_line"] <= item["end_line"] <= line_counts.get(item["path"], 0)
    ]
    steps = result["plan"]["steps"] if result["plan"] else []
    planned = [file for step in steps for file in step["files"]]
    impact = result["plan"]["impact"] if result["plan"] else []
    named = {item["path"] for item in (*valid, *planned, *impact)}
    created = {file["path"] for file in planned if file["action"] == "create"}
    unknown = unknown_paths(result["answer"] or "", {*paths, *created})
    expected = {item.partition("::")[0] for item in question.expected}
    found = [fact for fact in question.facts if any(_overlaps(fact.location, x) for x in valid)]
    return AnswerScore(
        len(cited),
        len(valid),
        len(found) / len(question.facts) if expected else None,
        len(expected & named) / len(expected) if expected else None,
        unknown,
        result["kind"] == "not_found" and not unknown,
    )


def _overlaps(location: tuple[str, int, int], cited: Mapping[str, Any]) -> bool:
    path, start, end = location
    return cited["path"] == path and cited["start_line"] <= end and start <= cited["end_line"]


def unknown_paths(text: str, known: Collection[str]) -> tuple[str, ...]:
    """File paths in the prose that no file has. A path may leave out its first directories."""
    prose = _LINK.sub(" ", _FENCED.sub(" ", text))
    found = dict.fromkeys(match.group().removeprefix("./") for match in _PATH.finditer(prose))
    return tuple(
        path
        for path in found
        if not any(item == path or item.endswith(f"/{path}") for item in known)
    )


# --- Grades ---


@dataclass(frozen=True)
class FactGrade:
    grade: Verdict
    reason: str


@dataclass(frozen=True)
class AnswerGrade:
    """One verdict for each fact of the question, in order."""

    question: str
    mode: str
    answer: str
    """The `answer_id` of the graded text, so that a grade never counts for another answer."""
    by: Grader
    facts: tuple[FactGrade, ...]

    @property
    def covered(self) -> int:
        return sum(item.grade == "covered" for item in self.facts)

    @property
    def contradicted(self) -> int:
        return sum(item.grade == "contradicted" for item in self.facts)


def answer_id(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]


def load_grades(path: Path) -> dict[tuple[str, str], AnswerGrade]:
    if not path.exists():
        return {}
    try:
        items = tomllib.loads(path.read_text(encoding="utf-8")).get("grades", [])
        grades = [
            AnswerGrade(
                item["question"],
                item["mode"],
                item["answer"],
                item["by"],
                tuple(FactGrade(fact["grade"], fact["reason"]) for fact in item["facts"]),
            )
            for item in items
        ]
    except (tomllib.TOMLDecodeError, KeyError, TypeError) as error:
        raise EvalError(f"{path.name} cannot be read: {error!r}") from None
    for grade in grades:
        wrong = {fact.grade for fact in grade.facts} - set(get_args(Verdict))
        if wrong or grade.by not in get_args(Grader):
            raise EvalError(f"{path.name}: {grade.question} has an unknown grade or grader")
    return {(grade.question, grade.mode): grade for grade in grades}


def save_grades(path: Path, grades: Mapping[tuple[str, str], AnswerGrade]) -> None:
    lines = ["# grade: covered, missing, or contradicted. by: hand, draft, or judge."]
    for grade in grades.values():
        lines += [
            "",
            "[[grades]]",
            f"question = {_quoted(grade.question)}",
            f"mode = {_quoted(grade.mode)}",
            f"answer = {_quoted(grade.answer)}",
            f"by = {_quoted(grade.by)}",
            "facts = [",
            *(
                f"  {{ grade = {_quoted(fact.grade)}, reason = {_quoted(fact.reason)} }},"
                for fact in grade.facts
            ),
            "]",
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join([*lines, ""]), encoding="utf-8", newline="\n")


def _quoted(text: str) -> str:
    # The escapes of JSON are also valid in a TOML string, apart from the delete character.
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "")
