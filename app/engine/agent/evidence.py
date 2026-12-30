"""Short ids for the source lines a model was shown. Citations are built from these."""

from dataclasses import dataclass
from typing import Literal

from app.engine.retrieval.scope import PinnedRepo

Shown = Literal["code", "graph_exact", "graph_heuristic"]
"""How the model came to see some lines: as source, or as the line behind a link in the graph."""


@dataclass(frozen=True)
class Evidence:
    """Lines of one file in one pinned ingest. `repo` holds the commit."""

    id: str
    repo: PinnedRepo
    path: str
    start_line: int
    end_line: int
    symbol: str | None


class EvidenceRegistry:
    def __init__(self) -> None:
        self._by_id: dict[str, Evidence] = {}
        self._by_place: dict[tuple[PinnedRepo, str, int, int], Evidence] = {}
        self._links: dict[str, set[Shown]] = {}
        self._read: dict[tuple[PinnedRepo, str], set[int]] = {}

    def __len__(self) -> int:
        return len(self._by_id)

    def add(
        self,
        repo: PinnedRepo,
        path: str,
        start_line: int,
        end_line: int,
        symbol: str | None = None,
        shown: Shown = "code",
    ) -> Evidence:
        """Register shown lines. The same lines always keep the same id."""
        place = (repo, path, start_line, end_line)
        evidence = self._by_place.get(place)
        if evidence is None:
            evidence = Evidence(f"E{len(self) + 1}", repo, path, start_line, end_line, symbol)
            self._by_id[evidence.id] = self._by_place[place] = evidence
        if shown == "code":
            self._read.setdefault((repo, path), set()).update(range(start_line, end_line + 1))
        else:
            self._links.setdefault(evidence.id, set()).add(shown)
        return evidence

    def get(self, evidence_id: str) -> Evidence | None:
        return self._by_id.get(evidence_id)

    def has_exact_link(self, evidence_id: str) -> bool:
        return "graph_exact" in self._links.get(evidence_id, ())

    def was_read(self, repo: PinnedRepo, path: str, start_line: int, end_line: int) -> bool:
        """Whether every line was shown as source, under this id or any other."""
        return self._read.get((repo, path), set()).issuperset(range(start_line, end_line + 1))

    def lines_read(self, repo: PinnedRepo, path: str) -> frozenset[int]:
        return frozenset(self._read.get((repo, path), ()))

    def all(self) -> tuple[Evidence, ...]:
        return tuple(self._by_id.values())
