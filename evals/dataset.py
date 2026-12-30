"""The question files in `evals/repos/`: one pinned repo each, with checked answers."""

import tomllib
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

REPOS_DIR = Path(__file__).parent / "repos"

Kind = Literal[
    "locate",
    "explain",
    "flow",
    "usage",
    "overview",
    "behavior",
    "rationale",
    "plan",
    "follow_up",
    "unanswerable",
]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PinnedSource(_Model):
    git_url: str
    branch: str
    commit: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]


class Fact(_Model):
    """`evidence` is `path:start-end` in the pinned commit."""

    text: str
    evidence: Annotated[str, StringConstraints(pattern=r"^[^:]+:\d+-\d+$")]

    @property
    def location(self) -> tuple[str, int, int]:
        path, _, lines = self.evidence.rpartition(":")
        start, _, end = lines.partition("-")
        return path, int(start), int(end)


class Question(_Model):
    """`expected` holds paths, or `path::Symbol`. `previous` is the turn a follow-up refers to."""

    id: str
    kind: Kind
    question: str
    previous: str | None = None
    expected: tuple[str, ...]
    facts: tuple[Fact, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_kind(self) -> "Question":
        if (self.kind == "unanswerable") == bool(self.expected):
            raise ValueError("Only an unanswerable question has nothing expected")
        if (self.kind == "follow_up") != (self.previous is not None):
            raise ValueError("A follow-up, and nothing else, needs a previous question")
        if len(set(self.expected)) != len(self.expected):
            raise ValueError("Expected items must be different")
        return self

    @property
    def search_text(self) -> str:
        return f"{self.previous} {self.question}" if self.previous else self.question


class Dataset(_Model):
    name: str
    repo: PinnedSource
    questions: tuple[Question, ...]


def load_datasets(directory: Path = REPOS_DIR) -> list[Dataset]:
    return [
        Dataset(name=path.stem, **tomllib.loads(path.read_text(encoding="utf-8")))
        for path in sorted(directory.glob("*.toml"))
    ]
