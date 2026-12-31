from dataclasses import dataclass, field

# Declarations with no code to run. They are never the target of a call or a base class.
TYPE_DECLARATIONS = frozenset({"interface", "type", "enum"})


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
    # For a Class node: `class`, `module`, `interface`, `type`, or `enum`.
    declaration: str | None = None
    # Ruby only. Rails can route to this method.
    public_instance: bool = False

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


@dataclass(frozen=True)
class RawReference:
    """A link the framework makes. `owner_id` is None when it belongs to the file.

    `via` is the edge's `via`, except for four values the resolver interprets: `action_callback`
    and `skip_callback` apply per controller action, `mixin` also adds methods to a class, and
    `bare_call` is a Ruby call written like a variable.
    """

    file_path: str
    line: int
    via: str
    name: str
    owner_id: str | None
    # False when a naming convention supplies the target.
    explicit: bool = True
    # Controller actions this applies to. None means every action.
    only: tuple[str, ...] | None = None
    excluded: tuple[str, ...] = ()


@dataclass(frozen=True)
class AngularComponent:
    symbol_id: str
    selectors: tuple[str, ...]
    template_url: str | None


@dataclass
class ParsedFile:
    path: str
    language: str | None
    symbols: list[Symbol] = field(default_factory=list)
    imports: list[RawImport] = field(default_factory=list)
    calls: list[RawCall] = field(default_factory=list)
    references: list[RawReference] = field(default_factory=list)
    components: list[AngularComponent] = field(default_factory=list)
    # Class id and member name to the class injected into that member.
    member_types: dict[tuple[str, str], str] = field(default_factory=dict)
    default_export: str | None = None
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
