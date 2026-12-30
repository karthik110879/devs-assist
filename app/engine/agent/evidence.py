"""Short ids for the source lines a model was shown. Citations are built from these."""

from dataclasses import dataclass

from app.engine.retrieval.scope import PinnedRepo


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

    def __len__(self) -> int:
        return len(self._by_id)

    def add(
        self,
        repo: PinnedRepo,
        path: str,
        start_line: int,
        end_line: int,
        symbol: str | None = None,
    ) -> Evidence:
        """Register shown lines. The same lines always keep the same id."""
        place = (repo, path, start_line, end_line)
        known = self._by_place.get(place)
        if known is not None:
            return known
        evidence = Evidence(f"E{len(self) + 1}", repo, path, start_line, end_line, symbol)
        self._by_id[evidence.id] = self._by_place[place] = evidence
        return evidence

    def get(self, evidence_id: str) -> Evidence | None:
        return self._by_id.get(evidence_id)

    def all(self) -> tuple[Evidence, ...]:
        return tuple(self._by_id.values())
