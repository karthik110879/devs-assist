"""Turn framework wiring into REFERENCES edges."""

import posixpath
import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field

from app.engine.graph.schema import file_node_id
from app.engine.parse.model import ParsedFile, RawReference, Symbol
from app.engine.resolve.imports import join_inside_repo
from app.engine.resolve.index import (
    SELF_RECEIVERS,
    Callee,
    RepoIndex,
    binding_for,
    class_method,
    constant_class,
    enclosing_class,
    imported_target,
    is_top_level,
    only,
    typed_member,
)
from app.engine.resolve.model import Resolution, ResolvedEdge

# Most arguments and props are plain values, so a miss says nothing about the graph.
UNCOUNTED = frozenset({"argument", "prop", "skip_callback", "bare_call"})
IRREGULAR_SINGULARS = {"people": "person", "children": "child"}

_CONTROLLER = re.compile(r"(?P<root>(?:.*/)?)app/controllers/(?P<name>.+)_controller\.rb")
_VIEW = re.compile(r"(?P<root>(?:.*/)?)app/views/(?P<name>.+)/[^/]+")
_APP_ROOT = re.compile(r"(?P<root>(?:.*/)?)(?:app|config)/")

Target = tuple[Symbol | str, Resolution]


@dataclass
class _Wiring:
    """Lookups that only framework references need."""

    # `app/views/jobs/show` to the files that start with it, one per format.
    templates: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    # Template file to the Angular components that use it.
    template_owners: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    selectors: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    callbacks: dict[str, list[RawReference]] = field(default_factory=lambda: defaultdict(list))


def add_mixins(index: RepoIndex) -> None:
    """Make methods of included modules reachable from the class. Run before resolving calls."""
    for item in index.files.values():
        for reference in item.references:
            if reference.via != "mixin" or reference.owner_id is None:
                continue
            module = constant_class(index, index.symbols.get(reference.owner_id), reference.name)
            if module is not None and module.id != reference.owner_id:
                # Ruby looks in the last included module first, and in modules before the parent.
                index.bases[reference.owner_id].insert(0, module.id)


def add_references(index: RepoIndex, edges: dict[ResolvedEdge, None]) -> int:
    """Add every REFERENCES edge and return how many references have no target in the repo."""
    wiring = _read_wiring(index)
    unresolved = 0
    for item in index.files.values():
        for reference in item.references:
            if reference.via in {"action_callback", "bare_call"}:
                continue
            from_id = reference.owner_id or file_node_id(index.repo_id, item.path)
            targets = _targets(index, wiring, item, reference)
            for target, resolution in targets:
                to_id = target if isinstance(target, str) else target.id
                _add(index, edges, from_id, to_id, reference.line, reference.via, resolution)
            unresolved += not targets and reference.via not in UNCOUNTED
    _add_default_views(index, wiring, edges)
    return unresolved + _add_action_callbacks(index, wiring, edges)


def _read_wiring(index: RepoIndex) -> _Wiring:
    wiring = _Wiring()
    for item in index.files.values():
        if _VIEW.fullmatch(item.path):
            folder, name = posixpath.split(item.path)
            wiring.templates[posixpath.join(folder, name.split(".")[0])].append(item.path)
        for component in item.components:
            for selector in component.selectors:
                wiring.selectors[selector].append(component.symbol_id)
            template = _relative_file(index, item.path, component.template_url)
            if template is not None:
                wiring.template_owners[template].append(component.symbol_id)
        for reference in item.references:
            if reference.owner_id and reference.via in {"action_callback", "skip_callback"}:
                wiring.callbacks[reference.owner_id].append(reference)
    return wiring


def _targets(
    index: RepoIndex, wiring: _Wiring, item: ParsedFile, reference: RawReference
) -> list[Target]:
    owner = index.symbols.get(reference.owner_id or "")
    name = reference.name
    if reference.via == "mixin":
        return _exact(constant_class(index, owner, name))
    if reference.via == "association":
        return _association(index, owner, reference)
    if reference.via == "callback":
        return _exact(class_method(index, [reference.owner_id or ""], name))
    if reference.via == "route":
        return _routed_actions(index, item.path, reference)
    if reference.via in {"view", "render"}:
        return _rendered_files(index, wiring, item.path, owner, reference)
    if reference.via == "jsx":
        return _exact(_named_target(index, item.path, owner, name, {"Class", "Function"}))
    if reference.via in {"prop", "argument"}:
        return _exact(_named_target(index, item.path, owner, name, {"Function", "Method"}))
    if reference.via in {"template", "style"}:
        path = _relative_file(index, item.path, name)
        return [] if path is None else [(file_node_id(index.repo_id, path), "exact")]
    if reference.via == "component":
        matches = wiring.selectors.get(name, [])
        return [(matches[0], "exact")] if len(matches) == 1 else []
    if reference.via == "event":
        owners = [owner.id] if owner else wiring.template_owners.get(item.path, [])
        return _event_handlers(index, owners, name)
    return []


def _exact(target: Symbol | None) -> list[Target]:
    return [] if target is None else [(target, "exact")]


def _association(index: RepoIndex, owner: Symbol | None, reference: RawReference) -> list[Target]:
    if reference.explicit:
        return _exact(constant_class(index, owner, reference.name))
    for name in _singular_forms(reference.name):
        found = constant_class(index, owner, _camelize(name))
        if found is not None:
            return [(found, "heuristic")]
    return []


def _singular_forms(name: str) -> Iterator[str]:
    yield name
    head, separator, last = name.rpartition("_")
    if last in IRREGULAR_SINGULARS:
        yield f"{head}{separator}{IRREGULAR_SINGULARS[last]}"
    if name.endswith("ies"):
        yield f"{name[:-3]}y"
    if name.endswith("s"):
        yield name[:-1]
    if name.endswith("es"):
        yield name[:-2]


def _camelize(name: str) -> str:
    return "::".join(
        "".join(word[:1].upper() + word[1:] for word in part.split("_"))
        for part in name.split("/")
    )


def _routed_actions(index: RepoIndex, path: str, reference: RawReference) -> list[Target]:
    root = _APP_ROOT.match(path)
    if root is None:
        return []
    name = reference.name.strip("/")
    controller = _controller_class(index, f"{root['root']}app/controllers/{name}_controller.rb")
    if controller is None:
        return []
    actions = (class_method(index, [controller.id], action) for action in reference.only or ())
    resolution: Resolution = "exact" if reference.explicit else "heuristic"
    return [(action, resolution) for action in actions if action is not None]


def _controller_class(index: RepoIndex, path: str) -> Symbol | None:
    # Match the file, because `api/jobs` can be `API::JobsController`.
    item = index.files.get(path)
    if item is None:
        return None
    expected = posixpath.basename(path).removesuffix(".rb").replace("_", "").lower()
    return only(
        {
            symbol.id: symbol
            for symbol in item.symbols
            if symbol.kind == "Class" and symbol.name.split("::")[-1].lower() == expected
        }.values()
    )


def _rendered_files(
    index: RepoIndex,
    wiring: _Wiring,
    path: str,
    owner: Symbol | None,
    reference: RawReference,
) -> list[Target]:
    root = _APP_ROOT.match(path)
    if root is None:
        return []
    views = f"{root['root']}app/views"
    folder, name = posixpath.split(reference.name.strip("/"))
    if reference.via == "render":
        name = f"_{name}"
    if folder:
        folders = [folder]
    elif view := _VIEW.fullmatch(path):
        folders = [view["name"]]
    else:
        folders = _view_folders(index, enclosing_class(index, owner))
    for candidate in folders:
        files = wiring.templates.get(f"{views}/{candidate}/{name}")
        if files:
            return [(file_node_id(index.repo_id, file), "exact") for file in files]
    shared = wiring.templates.get(f"{views}/application/{name}", []) if not folder else []
    return [(file_node_id(index.repo_id, file), "heuristic") for file in shared]


def _add_default_views(
    index: RepoIndex, wiring: _Wiring, edges: dict[ResolvedEdge, None]
) -> None:
    for symbol in index.symbols.values():
        controller = _CONTROLLER.fullmatch(symbol.file_path)
        if controller is None or not symbol.public_instance:
            continue
        for folder in _view_folders(index, index.parents.get(symbol.id)):
            files = wiring.templates.get(
                f"{controller['root']}app/views/{folder}/{symbol.name}", []
            )
            for file in files:
                to_id = file_node_id(index.repo_id, file)
                _add(index, edges, symbol.id, to_id, symbol.start_line, "view", "heuristic")
            if files:
                break


def _view_folders(index: RepoIndex, controller: Symbol | None) -> list[str]:
    """The controller's view folder, then those it inherits."""
    if controller is None:
        return []
    paths = [index.symbols[class_id].file_path for class_id in _ancestry(index, controller.id)]
    matches = (_CONTROLLER.fullmatch(path) for path in reversed(paths))
    return [match["name"] for match in matches if match is not None]


def _add_action_callbacks(
    index: RepoIndex, wiring: _Wiring, edges: dict[ResolvedEdge, None]
) -> int:
    """Link each controller action to the callbacks that run around it."""
    for class_id, members in index.members.items():
        inherited = _ancestry(index, class_id)
        callbacks = [item for owner_id in inherited for item in wiring.callbacks.get(owner_id, [])]
        if not callbacks:
            continue
        for action in members:
            if not action.public_instance:
                continue
            active: dict[str, RawReference] = {}
            for callback in callbacks:
                applies = (
                    callback.only is None or action.name in callback.only
                ) and action.name not in callback.excluded
                if callback.via == "action_callback":
                    # Rails keeps only the last declaration of a callback.
                    active.pop(callback.name, None)
                    if applies:
                        active[callback.name] = callback
                elif applies:
                    active.pop(callback.name, None)
            for callback in active.values():
                method = class_method(index, [class_id], callback.name)
                if method is None or method.id == action.id:
                    continue
                own = callback.owner_id == class_id
                _add(
                    index,
                    edges,
                    action.id,
                    method.id,
                    # An inherited callback is declared in another file.
                    callback.line if own else action.start_line,
                    "callback",
                    "exact" if callback.explicit else "heuristic",
                )
    return sum(
        callback.via == "action_callback"
        and class_method(index, [class_id], callback.name) is None
        for class_id, callbacks in wiring.callbacks.items()
        for callback in callbacks
    )


def _ancestry(index: RepoIndex, class_id: str) -> list[str]:
    """In-repo parents and mixins first, then the class, in the order Ruby loads them."""
    ordered: dict[str, None] = {}
    visiting: set[str] = set()

    def visit(current: str) -> None:
        if current in visiting:
            return
        visiting.add(current)
        for base in reversed(index.bases.get(current, [])):
            visit(base)
        ordered[current] = None

    visit(class_id)
    return list(ordered)


def _event_handlers(index: RepoIndex, owners: list[str], name: str) -> list[Target]:
    member, _, method = name.rpartition(".")
    resolution: Resolution = "exact" if len(owners) == 1 else "heuristic"
    found: list[Target] = []
    for class_id in owners:
        target_class = class_id
        if member:
            _, service = typed_member(index, index.symbols.get(class_id), f"this.{member}")
            if service is None:
                continue
            target_class = service.id
        handler = class_method(index, [target_class], method)
        if handler is not None:
            found.append((handler, resolution))
    return found


def _named_target(
    index: RepoIndex, path: str, owner: Symbol | None, name: str, kinds: set[str]
) -> Symbol | None:
    """Find a function or component used as a value. Only local and imported names count."""
    receiver, _, short_name = name.rpartition(".")
    target: Symbol | None = None
    if receiver in SELF_RECEIVERS:
        owner_class = enclosing_class(index, owner)
        if owner_class is not None:
            target = class_method(index, [owner_class.id], short_name)
    else:
        if not receiver:
            target = only(
                symbol
                for symbol in index.named_in(path, name)
                if symbol.kind != "Method" and _is_visible(index, symbol, owner)
            )
        binding = binding_for(index, path, name)
        if target is None and binding is not None and binding.path is not None:
            target = imported_target(index, binding, Callee(short_name, receiver or None))
    return target if target is not None and target.kind in kinds else None


def _is_visible(index: RepoIndex, symbol: Symbol, owner: Symbol | None) -> bool:
    """A nested function can only be named inside the function that defines it."""
    if is_top_level(symbol):
        return True
    parent = index.parents.get(symbol.id)
    while owner is not None:
        if parent is not None and owner.id == parent.id:
            return True
        owner = index.parents.get(owner.id)
    return False


def _relative_file(index: RepoIndex, path: str, target: str | None) -> str | None:
    if not target:
        return None
    joined = join_inside_repo(posixpath.dirname(path), target)
    return joined if joined in index.files else None


def _add(
    index: RepoIndex,
    edges: dict[ResolvedEdge, None],
    from_id: str,
    to_id: str,
    line: int,
    via: str,
    resolution: Resolution,
) -> None:
    edge = ResolvedEdge(index.repo_id, "REFERENCES", from_id, to_id, line, resolution, via)
    edges[edge] = None
