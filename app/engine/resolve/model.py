from dataclasses import dataclass, field
from typing import Literal

from app.engine.parse.model import Symbol

EdgeKind = Literal["DEFINES", "IMPORTS", "INHERITS", "CALLS", "REFERENCES"]
Resolution = Literal["exact", "heuristic", "unresolved"]


@dataclass(frozen=True)
class ExternalModule:
    id: str
    repo_id: str
    name: str


@dataclass(frozen=True)
class ResolvedEdge:
    repo_id: str
    kind: EdgeKind
    from_id: str
    to_id: str | None
    line: int
    resolution: Resolution
    # What made a REFERENCES link, such as `route` or `jsx`. None for other kinds.
    via: str | None = None


@dataclass
class ResolveResult:
    """Graph writer input. `edges` always have a target; `unresolved_calls` never do."""

    symbols: list[Symbol] = field(default_factory=list)
    external_modules: list[ExternalModule] = field(default_factory=list)
    edges: list[ResolvedEdge] = field(default_factory=list)
    unresolved_calls: list[ResolvedEdge] = field(default_factory=list)
    # Caller id to the names it calls that exist in the repo but could not be tied to one target.
    unresolved_names: dict[str, list[str]] = field(default_factory=dict)
    unresolved_references: int = 0

    @property
    def counts(self) -> dict[str, int]:
        external_ids = {module.id for module in self.external_modules}
        imports = [edge for edge in self.edges if edge.kind == "IMPORTS"]
        external = sum(1 for edge in imports if edge.to_id in external_ids)
        return {
            "defines": self._count("DEFINES"),
            "imports_resolved": len(imports) - external,
            "imports_external": external,
            "inherits": self._count("INHERITS"),
            "calls_resolved": self._count("CALLS"),
            "calls_unresolved": len(self.unresolved_calls),
            "references": self._count("REFERENCES"),
            "references_unresolved": self.unresolved_references,
        }

    def _count(self, kind: EdgeKind) -> int:
        return sum(1 for edge in self.edges if edge.kind == kind)
