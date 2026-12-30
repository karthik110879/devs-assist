"""Read React and Angular wiring, and functions passed as values in JavaScript and Python."""

import re

from tree_sitter import Node

from app.engine.parse.model import AngularComponent, ParsedFile, RawReference, Symbol
from app.engine.parse.nodes import (
    field_text,
    first_child,
    line_of,
    node_text,
    parse_source,
    walk,
)

JSX_TAGS = {"jsx_opening_element", "jsx_self_closing_element"}
VALUE_NODES = {"identifier", "attribute", "member_expression"}
SELF_NAMES = {"self", "cls", "this"}
STRING_NODES = {"string", "template_string"}

_NAME_CHAIN = re.compile(r"[\w$]+(?:\.[\w$#]+)*")
_TEMPLATE_CALL = re.compile(r"(?<![\w$.])([A-Za-z_][\w$]*(?:\.[\w$]+)*)\s*\(")
_ELEMENT_SELECTOR = re.compile(r"[A-Za-z][\w-]*")


def read_reference(
    path: str, node: Node, owner: Symbol | None, local_names: frozenset[str]
) -> list[RawReference]:
    owner_id = None if owner is None else owner.id
    if node.type in JSX_TAGS:
        name = field_text(node, "name")
        # Lowercase tags such as `div` are HTML elements.
        if name is None or not (name[0].isupper() or "." in name):
            return []
        if not _is_visible_chain(name, local_names):
            return []
        return [RawReference(path, line_of(node), "jsx", name, owner_id)]
    if node.type == "jsx_attribute":
        expression = first_child(node, "jsx_expression")
        values = [] if expression is None else expression.named_children
        return _passed_functions(path, "prop", values, owner_id, local_names)
    if node.type in {"call", "call_expression"}:
        arguments = node.child_by_field_name("arguments")
        values = [] if arguments is None else arguments.named_children
        return _passed_functions(path, "argument", values, owner_id, local_names)
    return []


def read_angular_class(path: str, node: Node, symbol: Symbol, parsed: ParsedFile) -> None:
    """Record injected member types, and the template, styles, and selector of a component."""
    _read_member_types(node, symbol, parsed)
    options = _component_options(node)
    if options is None:
        return
    template_url = _string(options.get("templateUrl"))
    selector = _string(options.get("selector")) or ""
    parsed.components.append(
        AngularComponent(
            symbol_id=symbol.id,
            selectors=tuple(
                part
                for item in selector.split(",")
                if _ELEMENT_SELECTOR.fullmatch(part := item.strip())
            ),
            template_url=template_url,
        )
    )
    if template_url:
        line = line_of(options["templateUrl"])
        parsed.references.append(RawReference(path, line, "template", template_url, symbol.id))
    for key in ("styleUrl", "styleUrls"):
        value = options.get(key)
        for item in [] if value is None else [value, *value.named_children]:
            if url := _string(item):
                parsed.references.append(
                    RawReference(path, line_of(item), "style", url, symbol.id)
                )
    template = options.get("template")
    if template is not None and template.type in STRING_NODES:
        root = parse_source("html", node_text(template)[1:-1]).root_node
        parsed.references.extend(
            read_template(path, root, symbol.id, line_offset=template.start_point.row)
        )


def read_template(
    path: str, root: Node, owner_id: str | None, *, line_offset: int = 0
) -> list[RawReference]:
    """Read event handlers and custom elements from an Angular template."""
    found: list[RawReference] = []
    for node in walk(root):
        line = line_of(node) + line_offset
        if node.type in {"start_tag", "self_closing_tag"}:
            tag = first_child(node, "tag_name")
            # Component selectors have a dash, which no HTML element does.
            if tag is not None and "-" in (name := node_text(tag)):
                found.append(RawReference(path, line, "component", name, owner_id))
        elif node.type == "attribute":
            name_node = first_child(node, "attribute_name")
            name = "" if name_node is None else node_text(name_node)
            if name.startswith("(") and name.endswith(")"):
                value = node_text(node).partition("=")[2]
                found.extend(
                    RawReference(path, line, "event", call.removeprefix("this."), owner_id)
                    for call in dict.fromkeys(_TEMPLATE_CALL.findall(value))
                )
    return found


def default_export(node: Node) -> str | None:
    """Return the name behind `export default`, looking through wrappers like `memo(Card)`."""
    if not any(child.type == "default" for child in node.children):
        return None
    declaration = node.child_by_field_name("declaration")
    if declaration is not None:
        return field_text(declaration, "name")
    value = node.child_by_field_name("value")
    while value is not None and value.type == "call_expression":
        arguments = value.child_by_field_name("arguments")
        named = [] if arguments is None else arguments.named_children
        value = named[0] if len(named) == 1 else None
    return node_text(value) if value is not None and value.type == "identifier" else None


def _passed_functions(
    path: str,
    via: str,
    values: list[Node],
    owner_id: str | None,
    local_names: frozenset[str],
) -> list[RawReference]:
    found: list[RawReference] = []
    for value in values:
        if value.type == "keyword_argument":
            value = value.child_by_field_name("value") or value
        name = node_text(value)
        if value.type in VALUE_NODES and _is_visible_chain(name, local_names):
            found.append(RawReference(path, line_of(value), via, name, owner_id))
    return found


def _is_visible_chain(name: str, local_names: frozenset[str]) -> bool:
    first = name.split(".")[0]
    return _NAME_CHAIN.fullmatch(name) is not None and (
        first in SELF_NAMES or first not in local_names
    )


def _component_options(node: Node) -> dict[str, Node] | None:
    candidates = list(node.named_children)
    if node.parent is not None:
        candidates.extend(node.parent.named_children)
    for decorator in candidates:
        if decorator.type != "decorator" or decorator.start_byte > node.end_byte:
            continue
        # In a list of classes, a decorator belongs to the class right after it.
        following = decorator.next_named_sibling
        while following is not None and following.type in {"decorator", "comment"}:
            following = following.next_named_sibling
        if decorator.parent != node and following != node:
            continue
        call = first_child(decorator, "call_expression")
        if call is None or field_text(call, "function") != "Component":
            continue
        arguments = call.child_by_field_name("arguments")
        options = None if arguments is None else first_child(arguments, "object")
        return {} if options is None else _pairs(options)
    return None


def _pairs(node: Node) -> dict[str, Node]:
    found: dict[str, Node] = {}
    for pair in node.named_children:
        value = pair.child_by_field_name("value")
        if pair.type == "pair" and value is not None:
            found[(field_text(pair, "key") or "").strip("\"'")] = value
    return found


def _read_member_types(node: Node, symbol: Symbol, parsed: ParsedFile) -> None:
    body = node.child_by_field_name("body")
    for member in [] if body is None else body.named_children:
        if member.type in {"public_field_definition", "field_definition"}:
            name = field_text(member, "name") or field_text(member, "property")
            type_name = _injected_type(member.child_by_field_name("value"))
            if name and type_name:
                parsed.member_types[(symbol.id, name)] = type_name
        elif member.type == "method_definition" and field_text(member, "name") == "constructor":
            parameters = member.child_by_field_name("parameters")
            for parameter in [] if parameters is None else parameters.named_children:
                # Only `private api: Api` style parameters become members.
                if not any(
                    child.type in {"accessibility_modifier", "readonly"}
                    for child in parameter.children
                ):
                    continue
                name = field_text(parameter, "pattern")
                type_name = _type_name(parameter.child_by_field_name("type"))
                if name and type_name:
                    parsed.member_types[(symbol.id, name)] = type_name


def _injected_type(value: Node | None) -> str | None:
    if value is None or value.type != "call_expression":
        return None
    arguments = value.child_by_field_name("arguments")
    if field_text(value, "function") != "inject" or arguments is None:
        return None
    first = next(iter(arguments.named_children), None)
    return node_text(first) if first is not None and first.type == "identifier" else None


def _type_name(annotation: Node | None) -> str | None:
    child = next(iter(annotation.named_children), None) if annotation is not None else None
    if child is not None and child.type == "generic_type":
        child = child.child_by_field_name("name")
    return node_text(child) if child is not None and child.type == "type_identifier" else None


def _string(node: Node | None) -> str | None:
    if node is None or node.type not in STRING_NODES:
        return None
    if first_child(node, "template_substitution") is not None:
        return None
    return node_text(node)[1:-1]
