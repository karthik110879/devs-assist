"""Read Rails wiring from Ruby syntax: mixins, associations, callbacks, routes, and renders."""

import re

from tree_sitter import Node

from app.engine.parse.model import RawReference, Symbol
from app.engine.parse.nodes import field_text, first_child, line_of, node_text

MIXIN_METHODS = {"include", "extend", "prepend"}
ASSOCIATION_METHODS = {"has_many", "has_one", "belongs_to", "has_and_belongs_to_many"}
VISIBILITY = {"private", "protected", "public"}
HTTP_VERBS = {"get", "post", "put", "patch", "delete", "match"}
RESOURCE_ACTIONS = ("index", "new", "create", "show", "edit", "update", "destroy")

_ACTION_CALLBACK = re.compile(r"(?:prepend_|append_)?(?:before|after|around)_(?:action|filter)")
_SKIP_CALLBACK = re.compile(r"skip_(?:before|after|around)_(?:action|filter)")
_MODEL_CALLBACK = re.compile(
    r"validate|(?:before|after|around)_(?:validation|save|create|update|destroy|commit|rollback"
    r"|initialize|find|touch|enqueue|perform|(?:save|create|update|destroy)_commit)"
)
_ROUTES_FILE = re.compile(r"(?:.*/)?config/routes(?:\.rb|/.+\.rb)")
_CONSTANT = re.compile(r"(?:::)?[A-Z]\w*(?:::[A-Z]\w*)*")


def is_routes_file(path: str) -> bool:
    return _ROUTES_FILE.fullmatch(path) is not None


def read_reference(
    path: str, node: Node, owner: Symbol | None, local_names: frozenset[str]
) -> list[RawReference]:
    owner_id = None if owner is None else owner.id
    if node.type == "identifier":
        if owner is None or owner.kind != "Method" or not _may_be_call(node, local_names):
            return []
        return [RawReference(path, line_of(node), "bare_call", node_text(node), owner_id)]
    if node.type != "call" or node.child_by_field_name("receiver") is not None:
        return []

    method = field_text(node, "method") or ""
    values, options = _arguments(node)
    if method == "render":
        return _renders(path, node, owner_id, values, options)
    if owner is None or owner.kind != "Class":
        return []
    line = line_of(node)
    if method in MIXIN_METHODS:
        names = [node_text(value) for value in values]
        return [
            RawReference(path, line, "mixin", name, owner_id)
            for name in names
            if _CONSTANT.fullmatch(name)
        ]
    if method in ASSOCIATION_METHODS:
        return _association(path, line, owner_id, values, options)

    if _ACTION_CALLBACK.fullmatch(method):
        via = "action_callback"
    elif _SKIP_CALLBACK.fullmatch(method):
        via = "skip_callback"
    elif _MODEL_CALLBACK.fullmatch(method):
        via = "callback"
    else:
        return []
    only, only_known = _names_option(options, "only")
    excluded, excluded_known = _names_option(options, "except")
    return [
        RawReference(
            path,
            line,
            via,
            name,
            owner_id,
            explicit=only_known and excluded_known,
            only=only,
            excluded=excluded or (),
        )
        for value in values
        if (name := _literal(value))
    ]


def read_routes(path: str, root: Node) -> list[RawReference]:
    found: list[RawReference] = []
    _read_routes(path, root, "", None, found)
    return found


def is_public_instance_method(node: Node) -> bool:
    """Rails only routes to public instance methods."""
    if node.type != "method" or node.parent is None:
        return False
    if node.parent.type == "argument_list":
        call = node.parent.parent
        return call is None or field_text(call, "method") not in {"private", "protected"}
    name = field_text(node, "name")
    visibility = "public"
    for sibling in node.parent.named_children:
        if sibling.type == "identifier" and sibling.start_byte < node.start_byte:
            text = node_text(sibling)
            visibility = text if text in VISIBILITY else visibility
        elif sibling.type == "call" and sibling.start_byte > node.start_byte:
            # `private :name` comes after the method it hides.
            if field_text(sibling, "method") in {"private", "protected"}:
                if name in {_literal(value) for value in _arguments(sibling)[0]}:
                    return False
    return visibility == "public"


def _may_be_call(node: Node, local_names: frozenset[str]) -> bool:
    parent = node.parent
    if parent is None or node_text(node) in local_names:
        return False
    field = "method" if parent.type == "call" else "name"
    return parent.child_by_field_name(field) != node


def _association(
    path: str,
    line: int,
    owner_id: str | None,
    values: list[Node],
    options: dict[str, Node],
) -> list[RawReference]:
    if "polymorphic" in options:
        return []
    if "class_name" in options:
        name = _literal(options["class_name"])
        return [RawReference(path, line, "association", name, owner_id)] if name else []
    source = options.get("source")
    name = _literal(source) if source is not None else _literal(values[0]) if values else None
    if not name:
        return []
    return [RawReference(path, line, "association", name, owner_id, explicit=False)]


def _renders(
    path: str,
    node: Node,
    owner_id: str | None,
    values: list[Node],
    options: dict[str, Node],
) -> list[RawReference]:
    in_controller = "app/controllers/" in path
    targets: list[tuple[str, Node]] = []
    if values:
        targets.append(("view" if in_controller else "render", values[0]))
    targets.extend(("view", options[key]) for key in ("action", "template") if key in options)
    if "partial" in options:
        targets.append(("render", options["partial"]))
    return [
        RawReference(path, line_of(node), via, name, owner_id)
        for via, value in targets
        if (name := _literal(value))
    ]


def _read_routes(
    path: str, node: Node, module: str, controller: str | None, found: list[RawReference]
) -> None:
    method = None
    if node.type == "call" and node.child_by_field_name("receiver") is None:
        method = field_text(node, "method")
    if method is None:
        for child in node.named_children:
            _read_routes(path, child, module, controller, found)
        return
    if method == "concern":
        return

    values, options = _arguments(node)
    names = [name for value in values if (name := _literal(value))]
    block = node.child_by_field_name("block")
    if method in {"resources", "resource"}:
        inner = module + _prefix(options)
        only, _ = _names_option(options, "only")
        excluded, _ = _names_option(options, "except")
        for name in names:
            target = _literal(options.get("controller"))
            target = target or (name if method == "resources" else pluralize(name))
            actions = tuple(
                action
                for action in RESOURCE_ACTIONS
                if (only is None or action in only)
                and action not in (excluded or ())
                and (method == "resources" or action != "index")
            )
            if actions:
                found.append(
                    RawReference(
                        path,
                        line_of(node),
                        "route",
                        inner + target,
                        None,
                        explicit=False,
                        only=actions,
                    )
                )
            if block is not None:
                _read_routes(path, block, inner, target, found)
        return

    if method in HTTP_VERBS or method == "root":
        found.extend(_verb_route(path, node, module, controller, names, options))
        return
    if method == "namespace":
        module += _prefix(options) or (f"{names[0]}/" if names else "")
    elif method == "scope":
        module += _prefix(options)
        controller = _literal(options.get("controller")) or controller
    elif method == "controller" and names:
        controller = names[0]
    if block is not None:
        _read_routes(path, block, module, controller, found)


def _verb_route(
    path: str,
    node: Node,
    module: str,
    controller: str | None,
    names: list[str],
    options: dict[str, Node],
) -> list[RawReference]:
    targets = [_literal(options["to"])] if "to" in options else []
    # `get "about" => "pages#about"` puts the target in the hash value.
    targets.extend(
        text for value in options.values() if (text := _literal(value)) and "#" in text
    )
    if not targets and field_text(node, "method") == "root":
        targets.extend(names)
    if not targets:
        controller = _literal(options.get("controller")) or controller
        action = _literal(options.get("action"))
        targets.extend([action] if action else [name for name in names if "/" not in name])

    found: dict[RawReference, None] = {}
    for target in targets:
        if not target:
            continue
        name, separator, action = target.rpartition("#")
        name = name if separator else controller or ""
        if name:
            reference = RawReference(
                path, line_of(node), "route", module + name, None, only=(action,)
            )
            found[reference] = None
    return list(found)


def _prefix(options: dict[str, Node]) -> str:
    module = _literal(options.get("module"))
    return f"{module}/" if module else ""


def pluralize(name: str) -> str:
    if re.search(r"[^aeiou]y$", name):
        return f"{name[:-1]}ies"
    return f"{name}es" if re.search(r"(?:s|x|ch|sh)$", name) else f"{name}s"


def _arguments(call: Node) -> tuple[list[Node], dict[str, Node]]:
    """Split a call into positional values and keyword options."""
    arguments = call.child_by_field_name("arguments")
    values: list[Node] = []
    options: dict[str, Node] = {}
    for child in [] if arguments is None else arguments.named_children:
        if child.type != "pair":
            values.append(child)
            continue
        key, value = child.child_by_field_name("key"), child.child_by_field_name("value")
        if key is not None and value is not None:
            options[_literal(key) or node_text(key)] = value
    return values, options


def _names_option(
    options: dict[str, Node], key: str
) -> tuple[tuple[str, ...] | None, bool]:
    """Return the listed names, and whether every one of them was a literal."""
    node = options.get(key)
    if node is None:
        return None, True
    items = (
        node.named_children if node.type in {"array", "symbol_array", "string_array"} else [node]
    )
    names = [_literal(item) for item in items]
    if not all(names):
        return None, False
    return tuple(name for name in names if name), True


def _literal(node: Node | None) -> str | None:
    if node is None:
        return None
    if node.type in {"simple_symbol", "hash_key_symbol", "bare_symbol", "bare_string"}:
        return node_text(node).removeprefix(":")
    if node.type in {"string", "delimited_symbol"}:
        if first_child(node, "interpolation") is not None:
            return None
        return "".join(node_text(child) for child in node.named_children)
    return None
