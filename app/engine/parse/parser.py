from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from tree_sitter import Node

from app.engine.graph.schema import file_node_id, symbol_node_id
from app.engine.parse import frontend, rails
from app.engine.parse.model import (
    TYPE_DECLARATIONS,
    ParsedFile,
    ParseResult,
    RawCall,
    RawImport,
    Symbol,
)
from app.engine.parse.nodes import field_text, first_child, node_text, parse_source, walk
from app.engine.parse.scope import FUNCTION_NODES, binds_function, bound_names

PARSER_BY_LANGUAGE = {
    "python": "python",
    "ruby": "ruby",
    "javascript": "javascript",
    "typescript": "typescript",
    "tsx": "tsx",
    "html": "html",
    "css": "css",
    "scss": "scss",
}
PARSER_BY_SUFFIX = {
    ".py": "python",
    ".rb": "ruby",
    ".rake": "ruby",
    ".ru": "ruby",
    ".erb": "embeddedtemplate",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".html": "html",
    ".css": "css",
    ".scss": "scss",
}
RUBY_FILENAMES = {"Gemfile", "Rakefile", "config.ru"}
RUBY_IMPORT_METHODS = {"require", "require_relative", "load"}
FILE_ONLY_PARSERS = {"css", "scss"}
JS_CLASS_NODES = {"class_declaration", "abstract_class_declaration"}
JS_FIELD_NODES = {"field_definition", "public_field_definition"}
JS_TYPE_NODES = {
    "interface_declaration": "interface",
    "type_alias_declaration": "type",
    "enum_declaration": "enum",
}
CONTEXT_WRAPPERS = {
    "decorated_definition",
    "export_statement",
    "lexical_declaration",
    "variable_declaration",
    "body_statement",
}


class ParseError(Exception):
    """Raised when a clone workspace cannot be parsed."""


def parser_name_for(path: str, language: str | None) -> str | None:
    name = Path(path).name
    if name in RUBY_FILENAMES:
        return "ruby"
    suffix = Path(path).suffix.lower()
    if suffix in PARSER_BY_SUFFIX:
        return PARSER_BY_SUFFIX[suffix]
    if language in PARSER_BY_LANGUAGE:
        return PARSER_BY_LANGUAGE[language]
    return None


def parse_file(
    repo_id: str,
    path: str,
    source: str,
    language: str | None = None,
) -> ParsedFile:
    parser_name = parser_name_for(path, language)
    if parser_name is None:
        return ParsedFile(path=path, language=language, skipped=True, skip_reason="parse_error")

    parsed = ParsedFile(path=path, language=language or parser_name)
    parsed.symbols.append(_file_symbol(repo_id, path, source))
    try:
        tree = parse_source(parser_name, source)
    except Exception:
        return ParsedFile(path=path, language=language, skipped=True, skip_reason="parse_error")
    if tree is None:
        return ParsedFile(path=path, language=language, skipped=True, skip_reason="parse_error")

    if parser_name in FILE_ONLY_PARSERS:
        return parsed
    if parser_name == "html":
        _extract_html(repo_id, path, source, tree.root_node, parsed)
        parsed.references.extend(frontend.read_template(path, tree.root_node, None))
        return parsed
    if parser_name == "embeddedtemplate":
        _extract_erb(repo_id, path, source, tree.root_node, parsed)
        return parsed
    _extract_code(repo_id, path, source, tree.root_node, parsed, parser_name)
    if parser_name == "ruby" and rails.is_routes_file(path):
        parsed.references.extend(rails.read_routes(path, tree.root_node))
    _drop_shadowed_types(parsed)
    return parsed


def parse_kept_files(
    repo_id: str,
    workspace: str | Path,
    files: list[dict[str, object]],
) -> ParseResult:
    root = Path(workspace)
    if not root.is_dir():
        raise ParseError("Clone workspace is missing")

    result = ParseResult()
    for row in files:
        if row.get("skipped"):
            continue
        relative = str(row["path"])
        language = str(row["language"]) if row.get("language") else None
        file_path = root / relative
        try:
            source = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            result.files.append(
                ParsedFile(
                    path=relative,
                    language=language,
                    skipped=True,
                    skip_reason="unreadable",
                )
            )
            continue
        result.files.append(parse_file(repo_id, relative, source, language))
    return result


def _file_symbol(repo_id: str, path: str, source: str) -> Symbol:
    line_count = source.count("\n") + (0 if source.endswith("\n") or source == "" else 1)
    if source == "":
        line_count = 1
    return Symbol(
        id=file_node_id(repo_id, path),
        repo_id=repo_id,
        kind="File",
        name=Path(path).name,
        qualified_name=path,
        file_path=path,
        start_line=1,
        end_line=max(line_count, 1),
        signature=None,
        docstring=None,
        source=source,
        context_start_line=1,
    )


def _extract_html(
    repo_id: str,
    path: str,
    source: str,
    root: Node,
    parsed: ParsedFile,
) -> None:
    for node in walk(root):
        if node.type != "script_element":
            continue
        raw = first_child(node, "raw_text")
        if raw is None:
            continue
        script = node_text(raw)
        if not script.strip():
            continue
        script_lang = _script_language(node)
        try:
            tree = parse_source(script_lang, script)
        except Exception:
            continue
        if tree is None:
            continue
        nested = ParsedFile(path=path, language=script_lang)
        _extract_code(repo_id, path, script, tree.root_node, nested, script_lang)
        _add_nested(parsed, nested, raw.start_point.row)


def _extract_erb(
    repo_id: str,
    path: str,
    source: str,
    root: Node,
    parsed: ParsedFile,
) -> None:
    for node in walk(root):
        if node.type != "code":
            continue
        code = node_text(node)
        if not code.strip():
            continue
        try:
            tree = parse_source("ruby", code)
        except Exception:
            continue
        if tree is None:
            continue
        nested = ParsedFile(path=path, language="ruby")
        _extract_code(repo_id, path, code, tree.root_node, nested, "ruby")
        _add_nested(parsed, nested, node.start_point.row)


def _add_nested(parsed: ParsedFile, nested: ParsedFile, line_offset: int) -> None:
    """Add code embedded in a template, with its lines counted from the start of the file."""
    parsed.symbols.extend(
        replace(
            symbol,
            start_line=symbol.start_line + line_offset,
            end_line=symbol.end_line + line_offset,
            context_start_line=symbol.context_start_line + line_offset,
        )
        for symbol in nested.symbols
    )
    parsed.imports.extend(_shift(nested.imports, line_offset))
    parsed.calls.extend(_shift(nested.calls, line_offset))
    parsed.references.extend(_shift(nested.references, line_offset))


def _shift(items: Sequence[Any], line_offset: int) -> list[Any]:
    return [replace(item, line=item.line + line_offset) for item in items]


def _drop_shadowed_types(parsed: ParsedFile) -> None:
    """A type and a class or function can share a name, and so a node id. Keep the code."""
    code_ids = {
        symbol.id for symbol in parsed.symbols if symbol.declaration not in TYPE_DECLARATIONS
    }
    parsed.symbols = [
        symbol
        for symbol in parsed.symbols
        if symbol.declaration not in TYPE_DECLARATIONS or symbol.id not in code_ids
    ]


def _extract_code(
    repo_id: str,
    path: str,
    source: str,
    root: Node,
    parsed: ParsedFile,
    parser_name: str,
) -> None:
    _walk_code(repo_id, path, source, root, parsed, parser_name, [], [], None, frozenset())


def _walk_code(
    repo_id: str,
    path: str,
    source: str,
    node: Node,
    parsed: ParsedFile,
    parser_name: str,
    class_stack: list[str],
    func_stack: list[str],
    owner: Symbol | None,
    local_names: frozenset[str],
) -> None:
    next_classes = class_stack
    next_funcs = func_stack
    symbol_count = len(parsed.symbols)

    if parser_name == "python":
        next_classes, next_funcs = _visit_python(
            repo_id, path, source, node, parsed, class_stack, func_stack
        )
    elif parser_name == "ruby":
        next_classes, next_funcs = _visit_ruby(
            repo_id, path, source, node, parsed, class_stack, func_stack
        )
    else:
        next_classes, next_funcs = _visit_js(
            repo_id, path, source, node, parsed, class_stack, func_stack
        )

    if len(parsed.symbols) > symbol_count:
        owner = parsed.symbols[-1]
        if owner.kind == "Class" and parser_name in {"typescript", "tsx"}:
            frontend.read_angular_class(path, node, owner, parsed)
    if node.type in FUNCTION_NODES:
        local_names |= bound_names(node)
    read_reference = rails.read_reference if parser_name == "ruby" else frontend.read_reference
    parsed.references.extend(read_reference(path, node, owner, local_names))

    for child in node.named_children:
        _walk_code(
            repo_id,
            path,
            source,
            child,
            parsed,
            parser_name,
            next_classes,
            next_funcs,
            owner,
            local_names,
        )


def _visit_python(
    repo_id: str,
    path: str,
    source: str,
    node: Node,
    parsed: ParsedFile,
    class_stack: list[str],
    func_stack: list[str],
) -> tuple[list[str], list[str]]:
    if node.type in {"import_statement", "import_from_statement"}:
        parsed.imports.append(_raw_import(path, node))
    elif node.type == "call":
        parsed.calls.append(_raw_call(path, node, "function"))
    elif node.type == "class_definition":
        name = field_text(node, "name") or "anonymous"
        qualified = _join_name(path, class_stack + [name])
        parsed.symbols.append(
            _symbol(
                repo_id,
                path,
                "Class",
                name,
                qualified,
                node,
                source,
                _python_doc(node),
                declaration="class",
            )
        )
        return class_stack + [name], []
    elif node.type == "function_definition":
        name = field_text(node, "name") or "anonymous"
        if class_stack and not func_stack:
            qualified = f"{_join_name(path, class_stack)}.{name}"
            kind = "Method"
        else:
            qualified = _join_name(path, func_stack + [name])
            kind = "Function"
        parsed.symbols.append(
            _symbol(repo_id, path, kind, name, qualified, node, source, _python_doc(node))
        )
        return class_stack, func_stack + [name]
    return class_stack, func_stack


def _visit_ruby(
    repo_id: str,
    path: str,
    source: str,
    node: Node,
    parsed: ParsedFile,
    class_stack: list[str],
    func_stack: list[str],
) -> tuple[list[str], list[str]]:
    if node.type == "call":
        method = field_text(node, "method")
        if method in RUBY_IMPORT_METHODS:
            parsed.imports.append(_raw_import(path, node, method))
        else:
            parsed.calls.append(_raw_call(path, node, "method"))
    elif node.type in {"class", "module"}:
        name = field_text(node, "name") or "anonymous"
        qualified = _join_name(path, class_stack + [name])
        parsed.symbols.append(
            _symbol(
                repo_id,
                path,
                "Class",
                name,
                qualified,
                node,
                source,
                None,
                declaration=node.type,
            )
        )
        return class_stack + [name], []
    elif node.type in {"method", "singleton_method"}:
        name = field_text(node, "name") or "anonymous"
        if class_stack and not func_stack:
            qualified = f"{_join_name(path, class_stack)}.{name}"
            kind = "Method"
        else:
            qualified = _join_name(path, func_stack + [name])
            kind = "Function"
        parsed.symbols.append(
            _symbol(
                repo_id,
                path,
                kind,
                name,
                qualified,
                node,
                source,
                None,
                public_instance=rails.is_public_instance_method(node),
            )
        )
        return class_stack, func_stack + [name]
    return class_stack, func_stack


def _visit_js(
    repo_id: str,
    path: str,
    source: str,
    node: Node,
    parsed: ParsedFile,
    class_stack: list[str],
    func_stack: list[str],
) -> tuple[list[str], list[str]]:
    if node.type == "import_statement":
        parsed.imports.append(_raw_import(path, node))
    elif node.type == "export_statement":
        # `export { Card } from "./card"` imports the file it re-exports from.
        if node.child_by_field_name("source") is not None:
            parsed.imports.append(_raw_import(path, node))
        parsed.default_export = parsed.default_export or frontend.default_export(node)
    elif node.type == "call_expression":
        parsed.calls.append(_raw_call(path, node, "function"))
    elif node.type in JS_CLASS_NODES:
        name = field_text(node, "name") or "anonymous"
        qualified = _join_name(path, class_stack + [name])
        parsed.symbols.append(
            _symbol(
                repo_id,
                path,
                "Class",
                name,
                qualified,
                node,
                source,
                None,
                declaration="class",
            )
        )
        return class_stack + [name], []
    elif node.type in JS_TYPE_NODES:
        name = field_text(node, "name") or "anonymous"
        parsed.symbols.append(
            _symbol(
                repo_id,
                path,
                "Class",
                name,
                _join_name(path, class_stack + [name]),
                node,
                source,
                None,
                declaration=JS_TYPE_NODES[node.type],
            )
        )
    elif node.type == "variable_declarator" or node.type in JS_FIELD_NODES:
        if not binds_function(node):
            return class_stack, func_stack
        name = _js_binding_name(node) or "anonymous"
        is_method = node.type in JS_FIELD_NODES and class_stack and not func_stack
        if is_method:
            qualified = f"{_join_name(path, class_stack)}.{name}"
            kind = "Method"
        else:
            qualified = _join_name(path, func_stack + [name])
            kind = "Function"
        # The declarator range includes `const name =`, which the arrow itself leaves out.
        parsed.symbols.append(_symbol(repo_id, path, kind, name, qualified, node, source, None))
        return class_stack, func_stack + [name]
    elif node.type in {
        "function_declaration",
        "method_definition",
        "generator_function_declaration",
    }:
        name = field_text(node, "name") or "anonymous"
        is_method = node.type == "method_definition" and class_stack and not func_stack
        if is_method:
            qualified = f"{_join_name(path, class_stack)}.{name}"
            kind = "Method"
        else:
            qualified = _join_name(path, func_stack + [name])
            kind = "Function"
        parsed.symbols.append(_symbol(repo_id, path, kind, name, qualified, node, source, None))
        return class_stack, func_stack + [name]
    return class_stack, func_stack


def _symbol(
    repo_id: str,
    path: str,
    kind: str,
    name: str,
    qualified: str,
    node: Node,
    source: str,
    docstring: str | None,
    *,
    declaration: str | None = None,
    public_instance: bool = False,
) -> Symbol:
    text = node_text(node)
    return Symbol(
        id=symbol_node_id(repo_id, qualified),
        repo_id=repo_id,
        kind=kind,
        name=name,
        qualified_name=qualified,
        file_path=path,
        start_line=node.start_point.row + 1,
        end_line=node.end_point.row + 1,
        signature=_signature(text),
        docstring=docstring,
        source=text,
        context_start_line=_context_start_line(node, source),
        declaration=declaration,
        public_instance=public_instance,
    )


def _python_doc(node: Node) -> str | None:
    body = node.child_by_field_name("body")
    if body is None:
        return None
    for child in body.named_children:
        if child.type == "docstring":
            return node_text(child).strip().strip("\"'")
        if child.type == "expression_statement" and child.named_children:
            first = child.named_children[0]
            if first.type == "string":
                return node_text(first).strip().strip("\"'")
        break
    return None


def _raw_import(path: str, node: Node, name: str | None = None) -> RawImport:
    return RawImport(
        file_path=path,
        line=node.start_point.row + 1,
        text=node_text(node).strip(),
        name=name or _import_name(node),
    )


def _raw_call(path: str, node: Node, field: str) -> RawCall:
    target = node.child_by_field_name(field)
    return RawCall(
        file_path=path,
        line=node.start_point.row + 1,
        text=node_text(node).strip(),
        name=node_text(target).strip() if target is not None else None,
    )


def _import_name(node: Node) -> str | None:
    for field in ("module_name", "source", "name"):
        child = node.child_by_field_name(field)
        if child is not None:
            return node_text(child).strip().strip("\"'")
    return None


def _script_language(script_element: Node) -> str:
    start = first_child(script_element, "start_tag")
    if start is None:
        return "javascript"
    attrs = " ".join(node_text(child).lower() for child in start.named_children)
    if "typescript" in attrs or 'lang="ts"' in attrs or "lang='ts'" in attrs:
        return "typescript"
    return "javascript"


def _join_name(path: str, parts: list[str]) -> str:
    return f"{path}::{'.'.join(parts)}"


def _js_binding_name(node: Node) -> str | None:
    child = node.child_by_field_name("name") or node.child_by_field_name("property")
    if child is None:
        for candidate in node.named_children:
            if candidate.type in {
                "identifier",
                "property_identifier",
                "private_property_identifier",
            }:
                child = candidate
                break
    if child is None:
        return None
    return node_text(child).strip() or None


def _context_start_line(node: Node, source: str) -> int:
    """Walk up through attached decorators, export wrappers, and comments on their own lines."""
    current = node
    start = node.start_point.row + 1
    lines = source.split("\n")
    while True:
        previous = current.prev_named_sibling
        if previous is not None and previous.type in {"comment", "decorator"}:
            if previous.end_point.row + 1 < start - 1:
                break
            if previous.type == "comment" and not _comment_on_own_lines(previous, lines):
                break
            start = previous.start_point.row + 1
            current = previous
            continue
        parent = current.parent
        if parent is None or parent.type not in CONTEXT_WRAPPERS:
            break
        if parent.type != "decorated_definition" and parent.named_children[0] != current:
            break
        current = parent
    return start


def _comment_on_own_lines(node: Node, lines: list[str]) -> bool:
    start_row, start_col = node.start_point.row, node.start_point.column
    end_row, end_col = node.end_point.row, node.end_point.column
    if start_row >= len(lines) or end_row >= len(lines):
        return False
    before = lines[start_row][:start_col].strip()
    after = lines[end_row][end_col:].strip()
    return not before and not after


def _signature(text: str) -> str | None:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return None
