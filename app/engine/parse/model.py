from dataclasses import dataclass, field


@dataclass(frozen=True)
class Symbol:
    id: str
    repo_id: str
    kind: str
    name: str
    qualified_name: str
    file_path: str
    start_line: int
    end_line: int
    signature: str | None
    docstring: str | None
    source: str
    # First line of the decorators, export keyword, and comments attached above the symbol.
    context_start_line: int = 0

    def __post_init__(self) -> None:
        if self.context_start_line == 0:
            object.__setattr__(self, "context_start_line", self.start_line)


@dataclass(frozen=True)
class RawImport:
    file_path: str
    line: int
    text: str
    name: str | None


@dataclass(frozen=True)
class RawCall:
    file_path: str
    line: int
    text: str
    name: str | None


@dataclass
class ParsedFile:
    path: str
    language: str | None
    symbols: list[Symbol] = field(default_factory=list)
    imports: list[RawImport] = field(default_factory=list)
    calls: list[RawCall] = field(default_factory=list)
    skipped: bool = False
    skip_reason: str | None = None


@dataclass
class ParseResult:
    files: list[ParsedFile] = field(default_factory=list)

    @property
    def parsed(self) -> int:
        return sum(1 for item in self.files if not item.skipped)

    @property
    def parse_skipped(self) -> int:
        return sum(1 for item in self.files if item.skipped)

    @property
    def symbols(self) -> int:
        return sum(len(item.symbols) for item in self.files)

    @property
    def imports(self) -> int:
        return sum(len(item.imports) for item in self.files)

    @property
    def calls(self) -> int:
        return sum(len(item.calls) for item in self.files)

    @property
    def counts(self) -> dict[str, int]:
        return {
            "parsed": self.parsed,
            "parse_skipped": self.parse_skipped,
            "symbols": self.symbols,
            "imports": self.imports,
            "calls": self.calls,
        }
