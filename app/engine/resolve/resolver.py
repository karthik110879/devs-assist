import builtins
import re
from collections.abc import Iterable

from app.engine.graph.schema import external_module_node_id, file_node_id
from app.engine.parse.model import ParsedFile, ParseResult, RawCall, Symbol
from app.engine.resolve.imports import read_import
from app.engine.resolve.index import (
    NAME_CHAIN,
    SELF_RECEIVERS,
    Callee,
    RepoIndex,
    binding_for,
    build_index,
    callable_by_name,
    class_method,
    constant_class,
    edge_to,
    enclosing_class,
    family_of,
    follow_reexports,
    imported_target,
    local_name,
    only,
    own_symbols,
    reachable,
    typed_member,
)
from app.engine.resolve.model import (
    ExternalModule,
    Resolution,
    ResolvedEdge,
    ResolveResult,
)
from app.engine.resolve.references import add_mixins, add_references

MAX_UNRESOLVED_NAMES = 20
# Rails and Ruby define these on almost everything, so a unique match in the repo proves nothing.
RUBY_GENERIC_NAMES = frozenset(
    """
    new call find create update save destroy delete build index show edit all where first last
    get set post put patch add remove open close read write run perform execute process start stop
    id name title url
    """.split()
)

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

_CALLEE = re.compile(r"(?:(?P<receiver>.+?)\s*\??\.\s*)?(?P<name>[\w$#]+)", re.DOTALL)
_SUPER = re.compile(r"super\s*(\([^()]*\))?")
_CONSTANT = re.compile(r"(?:::)?[A-Z]\w*(?:::[A-Z]\w*)*")
_LITERAL = re.compile(r"""[rbfuRBFU]{0,2}['"`]|[\[{\d/]""")


def resolve_repo(parse_result: ParseResult) -> ResolveResult:
    """Resolve one repo's parse output. Nothing outside `parse_result` can be a target."""
    result = ResolveResult()
    index = build_index(parse_result)
    if index is None:
        return result

    edges: dict[ResolvedEdge, None] = {}
    modules: dict[str, ExternalModule] = {}
    for item in index.files.values():
        result.symbols.extend(own_symbols(index, item))
        _add_defines(index, item, edges)
        _add_imports(index, item, edges, modules)
    follow_reexports(index)
    # Bases need every import binding, and calls need every base.
    for item in index.files.values():
        _add_inherits(index, item, edges)
    add_mixins(index)
    for item in index.files.values():
        _add_calls(index, item, edges, result)
        _add_bare_calls(index, item, edges)
    result.unresolved_references = add_references(index, edges)

    result.edges = list(edges)
    result.external_modules = list(modules.values())
    return result


def _add_defines(index: RepoIndex, item: ParsedFile, edges: dict[ResolvedEdge, None]) -> None:
    file_id = file_node_id(index.repo_id, item.path)
    for symbol in own_symbols(index, item):
        if symbol.kind == "File":
            continue
        parent = index.parents.get(symbol.id)
        from_id = file_id if parent is None else parent.id
        edges[edge_to(index, "DEFINES", from_id, symbol.id, symbol.start_line)] = None


def _add_imports(
    index: RepoIndex,
    item: ParsedFile,
    edges: dict[ResolvedEdge, None],
    modules: dict[str, ExternalModule],
) -> None:
    family = family_of(item)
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
            edges[edge_to(index, "IMPORTS", file_id, target_id, raw.line)] = None
        for name in found.names:
            index.bindings[item.path][name.local] = name
        index.wildcards[item.path].extend(found.wildcard_paths)
        for name in found.exports:
            index.exports[item.path][name.local] = name
        index.star_exports[item.path].extend(found.star_exports)


def _add_inherits(index: RepoIndex, item: ParsedFile, edges: dict[ResolvedEdge, None]) -> None:
    family = family_of(item)
    if family is None:
        return
    for symbol in own_symbols(index, item):
        if symbol.kind != "Class":
            continue
        for base_name in _base_names(symbol, family):
            base = _base_class(index, symbol, base_name, family)
            if base is None:
                continue
            index.bases[symbol.id].append(base.id)
            edges[edge_to(index, "INHERITS", symbol.id, base.id, symbol.start_line)] = None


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
    return [name for name in names if NAME_CHAIN.fullmatch(name)]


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


def _base_class(index: RepoIndex, symbol: Symbol, base: str, family: str) -> Symbol | None:
    separator = "::" if family == "ruby" else "."
    short_name = base.split(separator)[-1]

    def matches(candidate: Symbol) -> bool:
        if candidate.kind != "Class" or candidate.id == symbol.id:
            return False
        if family != "ruby":
            return True
        # `ActiveRecord::Base` must not match an in-repo `Admin::Base`.
        full_name = local_name(candidate).replace(".", "::")
        return f"::{full_name}".endswith(f"::{base}")

    binding = binding_for(index, symbol.file_path, base)
    if separator not in base or binding is None:
        local = [item for item in index.named_in(symbol.file_path, short_name) if matches(item)]
        if local:
            return only(local)
    if binding is not None:
        if binding.path is None:
            return None
        name = binding.symbol if binding.symbol and binding.local == base else short_name
        imported = only(item for item in index.named_in(binding.path, name) if matches(item))
        if imported is not None:
            return imported
    return only(item for item in index.named(family, short_name) if matches(item))


def _add_calls(
    index: RepoIndex,
    item: ParsedFile,
    edges: dict[ResolvedEdge, None],
    result: ResolveResult,
) -> None:
    family = family_of(item)
    if family is None:
        return
    callers = [
        symbol for symbol in own_symbols(index, item) if symbol.kind in {"Function", "Method"}
    ]
    file_id = file_node_id(index.repo_id, item.path)
    for call in item.calls:
        callee = _callee(call, family)
        caller = _caller(callers, call)
        owner = enclosing_class(index, caller)
        injected, service = typed_member(index, owner, callee.receiver if callee else None)
        if callee is not None and not injected:
            if _is_builtin(index, item.path, family, callee):
                continue
        from_id = file_id if caller is None else caller.id
        target: Symbol | None = None
        resolution: Resolution = "unresolved"
        if callee is not None and injected:
            if service is not None:
                target, resolution = class_method(index, [service.id], callee.name), "exact"
        elif callee is not None and family == "ruby" and _is_constant(callee.receiver):
            constant = constant_class(index, caller, callee.receiver or "")
            if constant is not None:
                method = "initialize" if callee.name == "new" else callee.name
                target, resolution = class_method(index, [constant.id], method), "exact"
                if target is None:
                    # Rails supplies methods such as `Job.find`, but the class is still known.
                    edge = ResolvedEdge(
                        index.repo_id,
                        "REFERENCES",
                        from_id,
                        constant.id,
                        call.line,
                        "exact",
                        "constant",
                    )
                    edges[edge] = None
                    continue
        elif callee is not None:
            target, resolution = _call_target(index, item.path, family, owner, callee)
        # `this.http.get()` inside `get` delegates; a guess must not call it recursion.
        if target is None or (resolution == "heuristic" and target.id == from_id):
            result.unresolved_calls.append(
                edge_to(index, "CALLS", from_id, None, call.line, "unresolved")
            )
            # `unresolved` here means the target is known to be outside the repo.
            if callee is not None and resolution != "unresolved":
                _record_name(index, family, from_id, callee.name, result)
        else:
            edges[edge_to(index, "CALLS", from_id, target.id, call.line, resolution)] = None


def _add_bare_calls(
    index: RepoIndex, item: ParsedFile, edges: dict[ResolvedEdge, None]
) -> None:
    """Add Ruby calls such as `job_params`, which look like variables without parentheses."""
    for reference in item.references:
        if reference.via != "bare_call" or reference.owner_id is None:
            continue
        owner = enclosing_class(index, index.symbols.get(reference.owner_id))
        method = None if owner is None else class_method(index, [owner.id], reference.name)
        if method is not None:
            edge = edge_to(index, "CALLS", reference.owner_id, method.id, reference.line)
            edges[edge] = None


def _record_name(
    index: RepoIndex, family: str, from_id: str, name: str, result: ResolveResult
) -> None:
    if (family, name) not in index.by_name:
        return
    names = result.unresolved_names.setdefault(from_id, [])
    if name not in names and len(names) < MAX_UNRESOLVED_NAMES:
        names.append(name)


def _is_constant(receiver: str | None) -> bool:
    return receiver is not None and _CONSTANT.fullmatch(receiver) is not None


def _callee(call: RawCall, family: str) -> Callee | None:
    if call.name is None:
        return None
    if family != "ruby":
        match = _CALLEE.fullmatch(call.name)
        return None if match is None else Callee(match["name"], match["receiver"])

    # Ruby call names leave out the receiver, so read it from the call text.
    method = re.escape(call.name) + r"(?![\w?!])"
    match = re.match(rf"([\w:@]+)\s*&?\.\s*{method}", call.text)
    if match is not None:
        return Callee(call.name, match.group(1))
    if re.match(method, call.text):
        return Callee(call.name, None)
    return Callee(call.name, call.text)


def _is_builtin(index: RepoIndex, path: str, family: str, callee: Callee) -> bool:
    if callee.receiver in SELF_RECEIVERS:
        return False
    binding = binding_for(index, path, callee.receiver or callee.name)
    if binding is not None and binding.path is not None:
        return False
    if callee.receiver is None:
        defined_here = any(
            callable_by_name(symbol, family) for symbol in index.named_in(path, callee.name)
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


def _call_target(
    index: RepoIndex,
    path: str,
    family: str,
    owner: Symbol | None,
    callee: Callee,
) -> tuple[Symbol | None, Resolution]:
    name, receiver = callee.name, callee.receiver
    if receiver is not None and _SUPER.fullmatch(receiver):
        bases = [] if owner is None else index.bases.get(owner.id, [])
        return class_method(index, bases, name), "exact"
    if receiver is not None and _LITERAL.match(receiver):
        return None, "unresolved"

    on_self = receiver in SELF_RECEIVERS
    if owner is not None and (on_self or (family == "ruby" and receiver is None)):
        method = class_method(index, [owner.id], name)
        if method is not None:
            return method, "exact"
    if family == "ruby" and not on_self and name in RUBY_GENERIC_NAMES:
        return None, "heuristic"

    binding = None if on_self else binding_for(index, path, receiver or name)
    # `util.run()` names its module, so an imported receiver outranks this file.
    if not on_self and (receiver is None or binding is None):
        local = [
            symbol
            for symbol in index.named_in(path, name)
            if reachable(symbol, receiver, family, same_file=True)
        ]
        if local:
            return _name_match(local, receiver)
    if binding is not None:
        if binding.path is None:
            return None, "unresolved"
        imported = imported_target(index, binding, callee)
        if imported is not None:
            return imported, "exact"
        # The import says where the name lives, so another file's function is not a match.
        if receiver is None or (binding.symbol is None and receiver == binding.local):
            return None, "heuristic"

    if not on_self:
        wildcard = {
            symbol.id: symbol
            for wildcard_path in index.wildcards.get(path, [])
            for symbol in index.named_in(wildcard_path, name)
            if reachable(symbol, receiver, family)
        }
        if wildcard:
            return _name_match(wildcard.values(), receiver)

    return (
        only(
            symbol
            for symbol in index.named(family, name)
            if reachable(symbol, receiver, family)
            # An imported object may be an instance of any class, but it is not another module.
            and (binding is None or enclosing_class(index, symbol) is not None)
        ),
        "heuristic",
    )


def _name_match(
    symbols: Iterable[Symbol], receiver: str | None
) -> tuple[Symbol | None, Resolution]:
    """A name is proof for a function, but only a guess for a method on an unknown object."""
    target = only(symbols)
    known = receiver is None and target is not None and target.kind != "Method"
    return target, "exact" if known else "heuristic"


