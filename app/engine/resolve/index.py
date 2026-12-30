"""Lookup tables over one repo's parsed symbols, shared by every resolver."""

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from app.engine.parse.model import TYPE_DECLARATIONS, ParsedFile, ParseResult, Symbol
from app.engine.resolve.imports import DEFAULT_EXPORT, ImportedName
from app.engine.resolve.model import EdgeKind, Resolution, ResolvedEdge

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
SELF_RECEIVERS = frozenset({"self", "cls", "this"})
NAME_CHAIN = re.compile(r"[\w$]+(?:\.[\w$]+)*")
Candidates = dict[str, Symbol]


@dataclass(frozen=True)
class Callee:
    """`receiver` is None for a bare call such as `helper()`."""

    name: str
    receiver: str | None


@dataclass
class RepoIndex:
    repo_id: str
    files: dict[str, ParsedFile] = field(default_factory=dict)
    symbols: dict[str, Symbol] = field(default_factory=dict)
    parents: dict[str, Symbol] = field(default_factory=dict)
    by_name: dict[tuple[str, str], Candidates] = field(default_factory=lambda: defaultdict(dict))
    in_file: dict[tuple[str, str], Candidates] = field(default_factory=lambda: defaultdict(dict))
    methods: dict[tuple[str, str], Candidates] = field(default_factory=lambda: defaultdict(dict))
    # Methods by class id.
    members: dict[str, list[Symbol]] = field(default_factory=lambda: defaultdict(list))
    # Ruby classes and modules by full name, such as `Admin::User`.
    constants: dict[str, Candidates] = field(default_factory=lambda: defaultdict(dict))
    # Parent classes, and in Ruby also included modules.
    bases: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    bindings: dict[str, dict[str, ImportedName]] = field(default_factory=lambda: defaultdict(dict))
    wildcards: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    exports: dict[str, dict[str, ImportedName]] = field(default_factory=lambda: defaultdict(dict))
    star_exports: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))

    def named(self, family: str, name: str) -> Iterable[Symbol]:
        return self.by_name.get((family, name), {}).values()

    def named_in(self, path: str, name: str) -> Iterable[Symbol]:
        return self.in_file.get((path, name), {}).values()


def build_index(parse_result: ParseResult) -> RepoIndex | None:
    parsed = [item for item in parse_result.files if not item.skipped and item.symbols]
    if not parsed:
        return None
    index = RepoIndex(repo_id=parsed[0].symbols[0].repo_id)
    for item in parsed:
        symbols = own_symbols(index, item)
        if not symbols:
            continue
        index.files[item.path] = item
        family = family_of(item)
        for position, symbol in enumerate(symbols):
            if symbol.kind == "File":
                continue
            parent = _parent(symbol, symbols[:position])
            if parent is not None:
                index.parents.setdefault(symbol.id, parent)
            index.symbols.setdefault(symbol.id, symbol)
            if symbol.declaration in TYPE_DECLARATIONS:
                continue
            if family == "ruby" and symbol.kind == "Class":
                index.constants[_constant_name(symbol)][symbol.id] = symbol
            short_name = symbol.name.split("::")[-1]
            index.in_file[(item.path, short_name)][symbol.id] = symbol
            if family is not None:
                index.by_name[(family, short_name)][symbol.id] = symbol
            if symbol.kind == "Method" and parent is not None:
                index.methods[(parent.id, symbol.name)][symbol.id] = symbol
                index.members[parent.id].append(symbol)
    return index


def own_symbols(index: RepoIndex, item: ParsedFile) -> list[Symbol]:
    return [symbol for symbol in item.symbols if symbol.repo_id == index.repo_id]


def family_of(item: ParsedFile) -> str | None:
    return FAMILY_BY_LANGUAGE.get(item.language or "")


def local_name(symbol: Symbol) -> str:
    return symbol.qualified_name.removeprefix(f"{symbol.file_path}::")


def owner_name_of(symbol: Symbol) -> str:
    # Strip the whole name, since a JS method can be called `[Symbol.iterator]`.
    return local_name(symbol).removesuffix(symbol.name).removesuffix(".")


def _parent(symbol: Symbol, earlier: list[Symbol]) -> Symbol | None:
    """Find the enclosing symbol. Parse order puts it before its children."""
    owner_name = owner_name_of(symbol)
    if not owner_name:
        return None
    for candidate in reversed(earlier):
        if not candidate.start_line <= symbol.start_line <= symbol.end_line <= candidate.end_line:
            continue
        name = local_name(candidate)
        # A function nested in `User.save` is named `save.inner`, without the class.
        if name == owner_name or (candidate.kind == "Method" and name.endswith(f".{owner_name}")):
            return candidate
    return None


def enclosing_class(index: RepoIndex, symbol: Symbol | None) -> Symbol | None:
    while symbol is not None and symbol.kind != "Class":
        symbol = index.parents.get(symbol.id)
    return symbol


def constant_class(index: RepoIndex, scope: Symbol | None, name: str) -> Symbol | None:
    """Resolve a Ruby constant the way Ruby does: innermost namespace first, never by suffix."""
    if name.startswith("::"):
        return only(index.constants.get(name[2:], {}).values())
    owner = enclosing_class(index, scope)
    parts = [] if owner is None else _constant_name(owner).split("::")
    for size in range(len(parts), -1, -1):
        found = index.constants.get("::".join([*parts[:size], name]))
        if found:
            return only(found.values())
    return None


def _constant_name(symbol: Symbol) -> str:
    return local_name(symbol).replace(".", "::")


def typed_member(
    index: RepoIndex, owner: Symbol | None, receiver: str | None
) -> tuple[bool, Symbol | None]:
    """Resolve `this.api` to its injected class. Also say whether an injection was found."""
    member = re.fullmatch(r"this\.([\w$#]+)", receiver or "")
    if owner is None or member is None:
        return False, None
    pending, seen = [owner.id], set()
    while pending:
        class_id = pending.pop(0)
        if class_id in seen:
            continue
        seen.add(class_id)
        path = index.symbols[class_id].file_path
        type_name = index.files[path].member_types.get((class_id, member.group(1)))
        if type_name is not None:
            return True, _class_in_scope(index, path, type_name)
        pending.extend(index.bases.get(class_id, []))
    return False, None


def _class_in_scope(index: RepoIndex, path: str, name: str) -> Symbol | None:
    binding = index.bindings.get(path, {}).get(name)
    if binding is not None and binding.path is None:
        return None
    source, short_name = (path, name)
    if binding is not None and binding.path is not None:
        source, short_name = binding.path, binding.symbol or name
    return only(
        symbol for symbol in index.named_in(source, short_name) if symbol.kind == "Class"
    )


def follow_reexports(index: RepoIndex) -> None:
    """Point each import at the file that defines the name, past any `index.ts` in between."""
    for bindings in index.bindings.values():
        for local, binding in bindings.items():
            if binding.path is None or binding.symbol is None:
                continue
            found = _definition(index, binding.path, binding.symbol, set())
            if found is None and binding.symbol == DEFAULT_EXPORT:
                # An anonymous default export has no name, so try the name it is imported as.
                found = binding.path, local
            if found is not None:
                bindings[local] = ImportedName(local, *found)


def _definition(
    index: RepoIndex, path: str, name: str, seen: set[tuple[str, str]]
) -> tuple[str, str | None] | None:
    if (path, name) in seen or path not in index.files:
        return None
    seen.add((path, name))
    exported = index.exports.get(path, {}).get(name)
    if exported is None and name == DEFAULT_EXPORT:
        name = index.files[path].default_export or name
    if any(is_top_level(symbol) for symbol in index.named_in(path, name)):
        return path, name
    passed_on = exported or index.bindings.get(path, {}).get(name)
    if passed_on is not None and passed_on.path is not None:
        if passed_on.symbol is None:
            return passed_on.path, None
        return _definition(index, passed_on.path, passed_on.symbol, seen)
    for star_path in index.star_exports.get(path, []) if name != DEFAULT_EXPORT else []:
        found = _definition(index, star_path, name, seen)
        if found is not None:
            return found
    return None


def class_method(index: RepoIndex, class_ids: list[str], name: str) -> Symbol | None:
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
            return only(found.values())
        pending.extend(index.bases.get(class_id, []))
    return None


def binding_for(index: RepoIndex, path: str, expression: str) -> ImportedName | None:
    """Match the longest imported prefix, so `a.b.run` finds `import a.b`."""
    bindings = index.bindings.get(path)
    chain = NAME_CHAIN.match(expression)
    if not bindings or chain is None:
        return None
    parts = chain.group().split(".")
    for size in range(len(parts), 0, -1):
        binding = bindings.get(".".join(parts[:size]))
        if binding is not None:
            return binding
    return None


def imported_target(index: RepoIndex, binding: ImportedName, callee: Callee) -> Symbol | None:
    assert binding.path is not None
    if callee.receiver is None:
        symbols = index.named_in(binding.path, binding.symbol or callee.name)
        return only(symbol for symbol in symbols if is_top_level(symbol))
    if not NAME_CHAIN.fullmatch(callee.receiver):
        return None
    if binding.symbol is not None:
        imported_class = only(
            symbol
            for symbol in index.named_in(binding.path, binding.symbol)
            if symbol.kind == "Class"
        )
        if imported_class is not None:
            return class_method(index, [imported_class.id], callee.name)
    path, name = binding.path, callee.name
    if binding.symbol is None:
        found = _definition(index, path, name, set())
        path, name = (path, name) if found is None else (found[0], found[1] or name)
    symbols = list(index.named_in(path, name))
    top_level = only(symbol for symbol in symbols if is_top_level(symbol))
    return top_level or only(symbols)


def reachable(
    symbol: Symbol,
    receiver: str | None,
    family: str,
    *,
    same_file: bool = False,
) -> bool:
    if receiver is not None:
        return symbol.kind == "Method" or is_top_level(symbol)
    return callable_by_name(symbol, family) and (
        same_file or symbol.kind == "Method" or is_top_level(symbol)
    )


def callable_by_name(symbol: Symbol, family: str) -> bool:
    """Only Ruby reaches a method without naming its receiver."""
    return symbol.kind != "Method" or family == "ruby"


def is_top_level(symbol: Symbol) -> bool:
    return symbol.kind in {"Class", "Function"} and not owner_name_of(symbol)


def only(symbols: Iterable[Symbol]) -> Symbol | None:
    """Return the single match. Ambiguous names stay unresolved."""
    found = list(symbols)
    return found[0] if len(found) == 1 else None


def edge_to(
    index: RepoIndex,
    kind: EdgeKind,
    from_id: str,
    to_id: str | None,
    line: int,
    resolution: Resolution = "exact",
) -> ResolvedEdge:
    return ResolvedEdge(index.repo_id, kind, from_id, to_id, line, resolution)
