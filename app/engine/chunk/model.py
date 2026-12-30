from dataclasses import dataclass, field
from typing import Literal

ChunkKind = Literal["function", "class", "module"]


@dataclass(frozen=True)
class CodeChunk:
    id: str
    repo_id: str
    kind: ChunkKind
    file_path: str
    file_id: str
    symbol_id: str
    start_line: int
    end_line: int
    part: int
    text: str


@dataclass
class ChunkResult:
    chunks: list[CodeChunk] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        return {
            "chunks": len(self.chunks),
            "function_chunks": self._count("function"),
            "class_chunks": self._count("class"),
            "module_chunks": self._count("module"),
        }

    def _count(self, kind: ChunkKind) -> int:
        return sum(1 for chunk in self.chunks if chunk.kind == kind)
