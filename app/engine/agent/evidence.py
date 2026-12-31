"""Short ids for the source lines a model was shown. Citations are built from these."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from app.engine.retrieval.scope import PinnedRepo

Shown = Literal["code", "listed", "graph_exact", "graph_heuristic"]
"""How the model came to see some lines: as source, as names taken from them, or as the line behind
a link in the graph."""

_Lines = dict[tuple[PinnedRepo, str], set[int]]


@dataclass(frozen=True)
class Evidence:
    """Lines of one file in one pinned ingest. `repo` holds the commit."""

    id: str
    repo: PinnedRepo
    path: str
    start_line: int
    end_line: int
    symbol: str | None


@dataclass(frozen=True)
class SavedItem:
    id: str
    repo_id: UUID
    path: str
    start_line: int
    end_line: int
    symbol: str | None
    shown: tuple[Shown, ...]


@dataclass(frozen=True)
class SavedEvidence:
    """`last_id` also counts items that were left out, so that no id is ever used twice."""

    last_id: int = 0
    items: tuple[SavedItem, ...] = ()


class _Cited(Protocol):
    repo_id: UUID
    path: str
    start_line: int
    end_line: int


class EvidenceRegistry:
    def __init__(self) -> None:
        self._last_id = 0
        self._by_id: dict[str, Evidence] = {}
        self._by_place: dict[tuple[PinnedRepo, str, int, int], Evidence] = {}
        self._shown: dict[str, set[Shown]] = {}
        # Lines shown as source in this run, those from earlier turns, and those only named.
        self._read: _Lines = {}
        self._read_earlier: _Lines = {}
        self._listed: _Lines = {}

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
        evidence = self._by_place.get((repo, path, start_line, end_line))
        if evidence is None:
            self._last_id += 1
            evidence = Evidence(f"E{self._last_id}", repo, path, start_line, end_line, symbol)
            self._register(evidence)
        self._mark(evidence, shown, self._read)
        return evidence

    def _register(self, evidence: Evidence) -> None:
        self._by_id[evidence.id] = evidence
        place = (evidence.repo, evidence.path, evidence.start_line, evidence.end_line)
        self._by_place[place] = evidence

    def _mark(self, evidence: Evidence, shown: Shown, read: _Lines) -> None:
        self._shown.setdefault(evidence.id, set()).add(shown)
        if shown in ("code", "listed"):
            lines = read if shown == "code" else self._listed
            found = lines.setdefault((evidence.repo, evidence.path), set())
            found.update(range(evidence.start_line, evidence.end_line + 1))

    def get(self, evidence_id: str) -> Evidence | None:
        return self._by_id.get(evidence_id)

    def has_exact_link(self, evidence_id: str) -> bool:
        return "graph_exact" in self._shown.get(evidence_id, ())

    def is_code(self, evidence_id: str) -> bool:
        return "code" in self._shown.get(evidence_id, ())

    def was_read(self, repo: PinnedRepo, path: str, start_line: int, end_line: int) -> bool:
        """Whether every line was shown, under this id or any other, in this turn or before."""
        seen = self.lines_read(repo, path, ever=True) | self._listed.get((repo, path), set())
        return seen.issuperset(range(start_line, end_line + 1))

    def lines_read(self, repo: PinnedRepo, path: str, *, ever: bool = False) -> frozenset[int]:
        """Lines shown as source in this run, or in any turn. Lines only named do not count."""
        read = self._read.get((repo, path), set())
        return frozenset(read | self._read_earlier.get((repo, path), set()) if ever else read)

    def all(self) -> tuple[Evidence, ...]:
        return tuple(self._by_id.values())

    def code_in(self, repo_id: UUID, path: str) -> list[Evidence]:
        """What was shown as source from one file, the longest parts first."""
        found = [
            item
            for item in self._by_id.values()
            if item.repo.repo_id == repo_id and item.path == path and self.is_code(item.id)
        ]
        return sorted(found, key=lambda item: item.start_line - item.end_line)

    # --- Between turns ---

    def reference(self, cited: _Cited) -> str | None:
        """How to cite these lines, such as `E7` or `E7:40-52`."""
        start, end = cited.start_line, cited.end_line
        around = [
            item
            for item in self._by_id.values()
            if item.repo.repo_id == cited.repo_id
            and item.path == cited.path
            and item.start_line <= start <= end <= item.end_line
        ]
        if not around:
            return None
        found = min(around, key=lambda item: item.end_line - item.start_line)
        if (found.start_line, found.end_line) == (start, end):
            return found.id
        return f"{found.id}:{start}" if start == end else f"{found.id}:{start}-{end}"

    def save(self, needed: Collection[str], limit: int) -> SavedEvidence:
        """Keep the needed items, and then the newest ones while there is room."""
        first = set(needed)
        ordered = sorted(
            self._by_id.values(), key=lambda item: (item.id not in first, -int(item.id[1:]))
        )
        kept = sorted(ordered[:limit], key=lambda item: int(item.id[1:]))
        return SavedEvidence(
            self._last_id,
            tuple(
                SavedItem(
                    item.id,
                    item.repo.repo_id,
                    item.path,
                    item.start_line,
                    item.end_line,
                    item.symbol,
                    tuple(sorted(self._shown[item.id])),
                )
                for item in kept
            ),
        )

    def restore(self, saved: SavedEvidence, repos: Sequence[PinnedRepo]) -> None:
        """Bring back what earlier turns saw of these repos. Other items are left out."""
        by_id = {repo.repo_id: repo for repo in repos}
        self._last_id = max(self._last_id, saved.last_id)
        for item in saved.items:
            repo = by_id.get(item.repo_id)
            if repo is None:
                continue
            evidence = Evidence(
                item.id, repo, item.path, item.start_line, item.end_line, item.symbol
            )
            self._register(evidence)
            for shown in item.shown:
                self._mark(evidence, shown, self._read_earlier)
