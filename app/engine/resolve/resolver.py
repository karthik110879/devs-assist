import builtins
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from app.engine.graph.schema import external_module_node_id, file_node_id
from app.engine.parse.model import ParsedFile, ParseResult, RawCall, Symbol
from app.engine.resolve.imports import ImportedName, read_import
from app.engine.resolve.model import (
    EdgeKind,
    ExternalModule,
    Resolution,
    ResolvedEdge,
    ResolveResult,
)

# Names only match inside one family, so a Python call never links to a Ruby method.
FAMILY_BY_LANGUAGE = {
    "python": "python",
    "ruby": "ruby",
    "embeddedtemplate": "ruby",
    "javascript": "js",
    "typescript": "js",
    "tsx": "js",
    "html": "js",
}
BUILTIN_FUNCTIONS = {
    "python": frozenset(dir(builtins)),
    "ruby": frozenset(
        """
        puts p print raise lambda proc loop format sprintf sleep rand exit block_given?
        attr_accessor attr_reader attr_writer include extend prepend private protected public
        """.split()
    ),
    "js": frozenset(
        """
        map filter forEach setTimeout clearTimeout setInterval clearInterval parseInt parseFloat
        isNaN String Number Boolean Array Object Symbol BigInt Promise Error fetch require import
        """.split()
    ),
}
BUILTIN_METHODS = {
    "python": frozenset(),
    "ruby": frozenset(
        """
        each map to_s to_sym to_a to_h inspect freeze dup send
        is_a? nil? empty? include? respond_to?
        """.split()
    ),
    "js": frozenset({"map", "filter", "forEach", "then", "catch", "finally"}),
}
JS_BUILTIN_OBJECTS = frozenset(
    {"console", "JSON", "Object", "Array", "Math", "Number", "String", "Promise", "Date"}
)
SELF_RECEIVERS = frozenset({"self", "cls", "this"})

_CALLEE = re.compile(r"(?:(?P<receiver>.+?)\s*\??\.\s*)?(?P<name>[\w$#]+)", re.DOTALL)
_NAME_CHAIN = re.compile(r"[\w$]+(?:\.[\w$]+)*")
_SUPER = re.compile(r"super\s*(\([^()]*\))?")
_LITERAL = re.compile(r"""[rbfuRBFU]{0,2}['"`]|[\[{\d/]""")

Candidates = dict[str, Symbol]


@dataclass(frozen=True)
class _Callee:
    """`receiver` is None for a bare call such as `helper()`."""

    name: str
    receiver: str | None


@dataclass
class _RepoIndex:
    repo_id: str
    files: dict[str, ParsedFile] = field(default_factory=dict)
    parents: dict[str, Symbol] = field(default_factory=dict)
    by_name: dict[tuple[str, str], Candidates] = field(default_factory=lambda: defaultdict(dict))
    in_file: dict[tuple[str, str], Candidates] = field(default_factory=lambda: defaultdict(dict))
    methods: dict[tuple[str, str], Candidates] = field(default_factory=lambda: defaultdict(dict))
    bases: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    bindings: dict[str, dict[str, ImportedName]] = field(default_factory=lambda: defaultdict(dict))
    wildcards: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))

    def named(self, family: str, name: str) -> Iterable[Symbol]:
        return self.by_name.get((family, name), {}).values()

    def named_in(self, path: str, name: str) -> Iterable[Symbol]:
        return self.in_file.get((path, name), {}).values()


def resolve_repo(parse_result: ParseResult) -> ResolveResult:
    """Resolve one repo's parse output. Nothing outside `parse_result` can be a target."""
    result = ResolveResult()
    index = _build_index(parse_result)
    if index is None:
        return result

    edges: dict[ResolvedEdge, None] = {}
    modules: dict[str, ExternalModule] = {}
    for item in index.files.values():
        result.symbols.extend(_own_symbols(index, item))
        _add_defines(index, item, edges)
        _add_imports(index, item, edges, modules)
    # Bases need every import binding, and calls need every base.
    for item in index.files.values():
        _add_inherits(index, item, edges)
    for item in index.files.values():
        _add_calls(index, item, edges, result.unresolved_calls)

    result.edges = list(edges)
    result.external_modules = list(modules.values())
    return result


def _build_index(parse_result: ParseResult) -> _RepoIndex | None:
    parsed = [item for item in parse_result.files if not item.skipped and item.symbols]
    if not parsed:
        return None
    index = _RepoIndex(repo_id=parsed[0].symbols[0].repo_id)
    for item in parsed:
        symbols = _own_symbols(index, item)
        if not symbols:
            continue
        index.files[item.path] = item
        family = _family(item)
        for position, symbol in enumerate(symbols):
            if symbol.kind == "File":
                continue
            parent = _parent(symbol, symbols[:position])
            if parent is not None:
                index.parents.setdefault(symbol.id, parent)
            short_name = symbol.name.split("::")[-1]
            index.in_file[(item.path, short_name)][symbol.id] = symbol
            if family is not None:
                index.by_name[(family, short_name)][symbol.id] = symbol
            if symbol.kind == "Method" and parent is not None:
                index.methods[(parent.id, symbol.name)][symbol.id] = symbol
    return index


def _own_symbols(index: _RepoIndex, item: ParsedFile) -> list[Symbol]:
    return [symbol for symbol in item.symbols if symbol.repo_id == index.repo_id]


def _family(item: ParsedFile) -> str | None:
    return FAMILY_BY_LANGUAGE.get(item.language or "")


def _local_name(symbol: Symbol) -> str:
    return symbol.qualified_name.removeprefix(f"{symbol.file_path}::")


def _owner_name(symbol: Symbol) -> str:
    # Strip the whole name, since a JS method can be called `[Symbol.iterator]`.
    return _local_name(symbol).removesuffix(symbol.name).removesuffix(".")


def _parent(symbol: Symbol, earlier: list[Symbol]) -> Symbol | None:
    """Find the enclosing symbol. Parse order puts it before its children."""
    owner_name = _owner_name(symbol)
    if not owner_name:
        return None
    for candidate in reversed(earlier):
        if not candidate.start_line <= symbol.start_line <= symbol.end_line <= candidate.end_line:
            continue
        name = _local_name(candidate)
        # A function nested in `User.save` is named `save.inner`, without the class.
        if name == owner_name or (candidate.kind == "Method" and name.endswith(f".{owner_name}")):
            return candidate
    return None


def _add_defines(index: _RepoIndex, item: ParsedFile, edges: dict[ResolvedEdge, None]) -> None:
    file_id = file_node_id(index.repo_id, item.path)
    for symbol in _own_symbols(index, item):
        if symbol.kind == "File":
            continue
        parent = index.parents.get(symbol.id)
        from_id = file_id if parent is None else parent.id
        edges[_edge(index, "DEFINES", from_id, symbol.id, symbol.start_line)] = None


def _add_imports(
    index: _RepoIndex,
    item: ParsedFile,
    edges: dict[ResolvedEdge, None],
    modules: dict[str, ExternalModule],
) -> None:
    family = _family(item)
    if family is None:
        return
    file_id = file_node_id(index.repo_id, item.path)
    for raw in item.imports:
        found = read_import(raw, family, index.files.keys())
        for module, path in found.targets.items():
            if path is None:
                target_id = external_module_node_id(index.repo_id, module)
                modules[target_id] = ExternalModule(target_id, index.repo_id, module)
            else:
                target_id = file_node_id(index.repo_id, path)
            edges[_edge(index, "IMPORTS", file_id, target_id, raw.line)] = None
        for name in found.names:
            index.bindings[item.path][name.local] = name
        index.wildcards[item.path].extend(found.wildcard_paths)


def _add_inherits(index: _RepoIndex, item: ParsedFile, edges: dict[ResolvedEdge, None]) -> None:
    family = _family(item)
    if family is None:
        return
    for symbol in _own_symbols(index, item):
        if symbol.kind != "Class":
            continue
        for base_name in _base_names(symbol, family):
            base = _base_class(index, symbol, base_name, family)
            if base is None:
                continue
            index.bases[symbol.id].append(base.id)
            edges[_edge(index, "INHERITS", symbol.id, base.id, symbol.start_line)] = None


def _base_names(symbol: Symbol, family: str) -> list[str]:
    declaration = re.search(rf"\bclass\s+{re.escape(symbol.name)}(?![\w$])", symbol.source)
    if declaration is None:
        return []
    rest = symbol.source[declaration.end() :]
    if family == "ruby":
        match = re.match(r"\s*<\s*(?:::)?([A-Z][\w:]*)", rest)
        return [] if match is None else [match.group(1)]
    if family == "js":
        header = _outside_brackets(rest, "<", ">", stop="{")
        match = re.search(r"\bextends\s+([\w$.]+)(?!\s*\(|[\w$.])", header)
        return [] if match is None else [match.group(1)]

    match = re.match(r"\s*(?:\[[^(]*\])?\s*\(", rest)
    if match is None:
        return []
    arguments = re.sub(r"#[^\n]*", "", rest[match.end() :])
    header = _outside_brackets(arguments, "([", ")]", stop=")")
    names = [part.strip() for part in header.split(",")]
    return [name for name in names if _NAME_CHAIN.fullmatch(name)]


def _outside_brackets(text: str, opening: str, closing: str, *, stop: str) -> str:
    """Return the text before `stop`, without anything nested in brackets."""
    kept: list[str] = []
    depth = 0
    previous = ""
    for char in text:
        if depth == 0 and char == stop:
            break
        if char in opening:
            depth += 1
        elif char in closing and previous != "=":
            depth -= 1
        elif depth == 0:
            kept.append(char)
        previous = char
    return "".join(kept)


def _base_class(index: _RepoIndex, symbol: Symbol, base: str, family: str) -> Symbol | None:
    separator = "::" if family == "ruby" else "."
    short_name = base.split(separator)[-1]

    def matches(candidate: Symbol) -> bool:
        if candidate.kind != "Class" or candidate.id == symbol.id:
            return False
        if family != "ruby":
            return True
        # `ActiveRecord::Base` must not match an in-repo `Admin::Base`.
        full_name = _local_name(candidate).replace(".", "::")
        return f"::{full_name}".endswith(f"::{base}")

    binding = _binding_for(index, symbol.file_path, base)
    if separator not in base or binding is None:
        local = [item for item in index.named_in(symbol.file_path, short_name) if matches(item)]
        if local:
            return _only(local)
    if binding is not None:
        if binding.path is None:
            return None
        name = binding.symbol if binding.symbol and binding.local == base else short_name
        imported = _only(item for item in index.named_in(binding.path, name) if matches(item))
        if imported is not None:
            return imported
    return _only(item for item in index.named(family, short_name) if matches(item))


def _add_calls(
    index: _RepoIndex,
    item: ParsedFile,
    edges: dict[ResolvedEdge, None],
    unresolved: list[ResolvedEdge],
) -> None:
    family = _family(item)
    if family is None:
        return
    callers = [
        symbol for symbol in _own_symbols(index, item) if symbol.kind in {"Function", "Method"}
    ]
    file_id = file_node_id(index.repo_id, item.path)
    for call in item.calls:
        callee = _callee(call, family)
        if callee is not None and _is_builtin(index, item.path, family, callee):
            continue
        caller = _caller(callers, call)
        from_id = file_id if caller is None else caller.id
        target: Symbol | None = None
        resolution: Resolution = "unresolved"
        if callee is not None:
            owner = _enclosing_class(index, caller)
            target, resolution = _call_target(index, item.path, family, owner, callee)
        # `this.http.get()` inside `get` delegates; a guess must not call it recursion.
        if target is None or (resolution == "heuristic" and target.id == from_id):
            unresolved.append(_edge(index, "CALLS", from_id, None, call.line, "unresolved"))
        else:
            edges[_edge(index, "CALLS", from_id, target.id, call.line, resolution)] = None


def _callee(call: RawCall, family: str) -> _Callee | None:
    if call.name is None:
        return None
    if family != "ruby":
        match = _CALLEE.fullmatch(call.name)
        return None if match is None else _Callee(match["name"], match["receiver"])

    # Ruby call names leave out the receiver, so read it from the call text.
    method = re.escape(call.name) + r"(?![\w?!])"
    match = re.match(rf"([\w:@]+)\s*&?\.\s*{method}", call.text)
    if match is not None:
        return _Callee(call.name, match.group(1))
    if re.match(method, call.text):
        return _Callee(call.name, None)
    return _Callee(call.name, call.text)


def _is_builtin(index: _RepoIndex, path: str, family: str, callee: _Callee) -> bool:
    if callee.receiver in SELF_RECEIVERS:
        return False
    binding = _binding_for(index, path, callee.receiver or callee.name)
    if binding is not None and binding.path is not None:
        return False
    if callee.receiver is None:
        defined_here = any(
            _callable_by_name(symbol, family) for symbol in index.named_in(path, callee.name)
        )
        return callee.name in BUILTIN_FUNCTIONS[family] and not defined_here
    if family == "js" and callee.receiver in JS_BUILTIN_OBJECTS:
        return True
    return callee.name in BUILTIN_METHODS[family]


def _caller(callers: list[Symbol], call: RawCall) -> Symbol | None:
    # The text check separates functions that share a line.
    enclosing = [
        symbol
        for symbol in callers
        if symbol.start_line <= call.line <= symbol.end_line and call.text in symbol.source
    ]
    return min(enclosing, key=lambda symbol: len(symbol.source), default=None)


def _enclosing_class(index: _RepoIndex, symbol: Symbol | None) -> Symbol | None:
    while symbol is not None and symbol.kind != "Class":
        symbol = index.parents.get(symbol.id)
    return symbol


def _call_target(
    index: _RepoIndex,
    path: str,
    family: str,
    owner: Symbol | None,
    callee: _Callee,
) -> tuple[Symbol | None, Resolution]:
    name, receiver = callee.name, callee.receiver
    if receiver is not None and _SUPER.fullmatch(receiver):
        bases = [] if owner is None else index.bases.get(owner.id, [])
        return _class_method(index, bases, name), "exact"
    if receiver is not None and _LITERAL.match(receiver):
        return None, "unresolved"

    on_self = receiver in SELF_RECEIVERS
    if owner is not None and (on_self or (family == "ruby" and receiver is None)):
        method = _class_method(index, [owner.id], name)
        if method is not None:
            return method, "exact"

    binding = None if on_self else _binding_for(index, path, receiver or name)
    # `util.run()` names its module, so an imported receiver outranks this file.
    if not on_self and (receiver is None or binding is None):
        local = [
            symbol
            for symbol in index.named_in(path, name)
            if _reachable(symbol, receiver, family, same_file=True)
        ]
        if local:
            return _name_match(local, receiver)
    if binding is not None:
        if binding.path is None:
            return None, "unresolved"
        imported = _imported_target(index, binding, callee)
        if imported is not None:
            return imported, "exact"

    if not on_self:
        wildcard = {
            symbol.id: symbol
            for wildcard_path in index.wildcards.get(path, [])
            for symbol in index.named_in(wildcard_path, name)
            if _reachable(symbol, receiver, family)
        }
        if wildcard:
            return _name_match(wildcard.values(), receiver)

    return (
        _only(
            symbol
            for symbol in index.named(family, name)
            if _reachable(symbol, receiver, family)
        ),
        "heuristic",
    )


def _name_match(
    symbols: Iterable[Symbol], receiver: str | None
) -> tuple[Symbol | None, Resolution]:
    """A name is proof for a function, but only a guess for a method on an unknown object."""
    target = _only(symbols)
    known = receiver is None and target is not None and target.kind != "Method"
    return target, "exact" if known else "heuristic"


def _imported_target(index: _RepoIndex, binding: ImportedName, callee: _Callee) -> Symbol | None:
    assert binding.path is not None
    if callee.receiver is None:
        symbols = index.named_in(binding.path, binding.symbol or callee.name)
        return _only(symbol for symbol in symbols if _is_top_level(symbol))
    if not _NAME_CHAIN.fullmatch(callee.receiver):
        return None
    if binding.symbol is not None:
        imported_class = _only(
            symbol
            for symbol in index.named_in(binding.path, binding.symbol)
            if symbol.kind == "Class"
        )
        if imported_class is not None:
            return _class_method(index, [imported_class.id], callee.name)
    symbols = list(index.named_in(binding.path, callee.name))
    top_level = _only(symbol for symbol in symbols if _is_top_level(symbol))
    return top_level or _only(symbols)


def _class_method(index: _RepoIndex, class_ids: list[str], name: str) -> Symbol | None:
    """Look on each class, then on its in-repo bases."""
    pending = list(class_ids)
    seen: set[str] = set()
    while pending:
        class_id = pending.pop(0)
        if class_id in seen:
            continue
        seen.add(class_id)
        found = index.methods.get((class_id, name))
        if found:
            return _only(found.values())
        pending.extend(index.bases.get(class_id, []))
    return None


def _binding_for(index: _RepoIndex, path: str, expression: str) -> ImportedName | None:
    """Match the longest imported prefix, so `a.b.run` finds `import a.b`."""
    bindings = index.bindings.get(path)
    chain = _NAME_CHAIN.match(expression)
    if not bindings or chain is None:
        return None
    parts = chain.group().split(".")
    for size in range(len(parts), 0, -1):
        binding = bindings.get(".".join(parts[:size]))
        if binding is not None:
            return binding
    return None


def _reachable(
    symbol: Symbol,
    receiver: str | None,
    family: str,
    *,
    same_file: bool = False,
) -> bool:
    if receiver is not None:
        return symbol.kind == "Method" or _is_top_level(symbol)
    return _callable_by_name(symbol, family) and (
        same_file or symbol.kind == "Method" or _is_top_level(symbol)
    )


def _callable_by_name(symbol: Symbol, family: str) -> bool:
    """Only Ruby reaches a method without naming its receiver."""
    return symbol.kind != "Method" or family == "ruby"


def _is_top_level(symbol: Symbol) -> bool:
    return symbol.kind in {"Class", "Function"} and not _owner_name(symbol)


def _only(symbols: Iterable[Symbol]) -> Symbol | None:
    """Return the single match. Ambiguous names stay unresolved."""
    found = list(symbols)
    return found[0] if len(found) == 1 else None


def _edge(
    index: _RepoIndex,
    kind: EdgeKind,
    from_id: str,
    to_id: str | None,
    line: int,
    resolution: Resolution = "exact",
) -> ResolvedEdge:
    return ResolvedEdge(index.repo_id, kind, from_id, to_id, line, resolution)
