"""Score a ranked list of hits against the items a question expects."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from statistics import fmean

TOP = 10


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
