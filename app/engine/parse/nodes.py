"""Small helpers for reading Tree-sitter nodes."""

from functools import lru_cache

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language


@lru_cache(maxsize=16)
def _language(name: str):
    return get_language(name)


def parse_source(name: str, source: str):
    return Parser(_language(name)).parse(source.encode("utf-8"))


def node_text(node: Node) -> str:
    text = node.text
    if text is None:
        return ""
    if isinstance(text, bytes):
        return text.decode("utf-8", errors="replace")
    return str(text)


def field_text(node: Node, field: str) -> str | None:
    child = node.child_by_field_name(field)
    if child is None:
        return None
    return node_text(child).strip() or None


def first_child(node: Node, node_type: str) -> Node | None:
    for child in node.named_children:
        if child.type == node_type:
            return child
    return None


def walk(node: Node) -> list[Node]:
    found = [node]
    for child in node.named_children:
        found.extend(walk(child))
    return found


def line_of(node: Node) -> int:
    return node.start_point.row + 1
