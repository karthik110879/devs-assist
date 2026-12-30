from dataclasses import dataclass, field
from typing import Literal

from app.engine.parse.model import Symbol

EdgeKind = Literal["DEFINES", "IMPORTS", "INHERITS", "CALLS"]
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


@dataclass
class ResolveResult:
    """Graph writer input. `edges` always have a target; `unresolved_calls` never do."""

    symbols: list[Symbol] = field(default_factory=list)
    external_modules: list[ExternalModule] = field(default_factory=list)
    edges: list[ResolvedEdge] = field(default_factory=list)
    unresolved_calls: list[ResolvedEdge] = field(default_factory=list)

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
        }

    def _count(self, kind: EdgeKind) -> int:
        return sum(1 for edge in self.edges if edge.kind == kind)
