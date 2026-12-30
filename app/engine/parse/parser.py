from functools import lru_cache
from pathlib import Path

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from app.engine.graph.schema import file_node_id, symbol_node_id
from app.engine.parse.model import ParsedFile, ParseResult, RawCall, RawImport, Symbol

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
JS_FUNCTION_VALUES = {"arrow_function", "function_expression", "generator_function"}
JS_WRAPPERS = {"memo", "forwardRef"}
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
        tree = _parse_source(parser_name, source)
    except Exception:
        return ParsedFile(path=path, language=language, skipped=True, skip_reason="parse_error")
    if tree is None:
        return ParsedFile(path=path, language=language, skipped=True, skip_reason="parse_error")

    if parser_name in FILE_ONLY_PARSERS:
        return parsed
    if parser_name == "html":
        _extract_html(repo_id, path, source, tree.root_node, parsed)
        return parsed
    if parser_name == "embeddedtemplate":
        _extract_erb(repo_id, path, source, tree.root_node, parsed)
        return parsed
    _extract_code(repo_id, path, source, tree.root_node, parsed, parser_name)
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


@lru_cache(maxsize=16)
def _language(name: str):
    return get_language(name)


def _parser(name: str) -> Parser:
    return Parser(_language(name))


def _parse_source(name: str, source: str):
    return _parser(name).parse(source.encode("utf-8"))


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
    for node in _walk(root):
        if node.type != "script_element":
            continue
        raw = _first_child(node, "raw_text")
        if raw is None:
            continue
        script = _node_text(raw)
        if not script.strip():
            continue
        script_lang = _script_language(node)
        try:
            tree = _parse_source(script_lang, script)
        except Exception:
            continue
        if tree is None:
            continue
        nested = ParsedFile(path=path, language=script_lang)
        _extract_code(repo_id, path, script, tree.root_node, nested, script_lang)
        line_offset = raw.start_point.row
        parsed.symbols.extend(_shift_symbols(nested.symbols, line_offset))
        parsed.imports.extend(_shift_imports(nested.imports, line_offset))
        parsed.calls.extend(_shift_calls(nested.calls, line_offset))


def _extract_erb(
    repo_id: str,
    path: str,
    source: str,
    root: Node,
    parsed: ParsedFile,
) -> None:
    for node in _walk(root):
        if node.type != "code":
            continue
        code = _node_text(node)
        if not code.strip():
            continue
        try:
            tree = _parse_source("ruby", code)
        except Exception:
            continue
        if tree is None:
            continue
        nested = ParsedFile(path=path, language="ruby")
        _extract_code(repo_id, path, code, tree.root_node, nested, "ruby")
        line_offset = node.start_point.row
        parsed.symbols.extend(_shift_symbols(nested.symbols, line_offset))
        parsed.imports.extend(_shift_imports(nested.imports, line_offset))
        parsed.calls.extend(_shift_calls(nested.calls, line_offset))


def _extract_code(
    repo_id: str,
    path: str,
    source: str,
    root: Node,
    parsed: ParsedFile,
    parser_name: str,
) -> None:
    _walk_code(repo_id, path, source, root, parsed, parser_name, [], [])


def _walk_code(
    repo_id: str,
    path: str,
    source: str,
    node: Node,
    parsed: ParsedFile,
    parser_name: str,
    class_stack: list[str],
    func_stack: list[str],
) -> None:
    next_classes = class_stack
    next_funcs = func_stack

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
        name = _field_text(node, "name") or "anonymous"
        qualified = _join_name(path, class_stack + [name])
        parsed.symbols.append(
            _symbol(repo_id, path, "Class", name, qualified, node, source, _python_doc(node))
        )
        return class_stack + [name], []
    elif node.type == "function_definition":
        name = _field_text(node, "name") or "anonymous"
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
        method = _field_text(node, "method")
        if method in RUBY_IMPORT_METHODS:
            parsed.imports.append(_raw_import(path, node, method))
        else:
            parsed.calls.append(_raw_call(path, node, "method"))
    elif node.type in {"class", "module"}:
        name = _field_text(node, "name") or "anonymous"
        qualified = _join_name(path, class_stack + [name])
        parsed.symbols.append(
            _symbol(repo_id, path, "Class", name, qualified, node, source, None)
        )
        return class_stack + [name], []
    elif node.type in {"method", "singleton_method"}:
        name = _field_text(node, "name") or "anonymous"
        if class_stack and not func_stack:
            qualified = f"{_join_name(path, class_stack)}.{name}"
            kind = "Method"
        else:
            qualified = _join_name(path, func_stack + [name])
            kind = "Function"
        parsed.symbols.append(_symbol(repo_id, path, kind, name, qualified, node, source, None))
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
    elif node.type == "call_expression":
        parsed.calls.append(_raw_call(path, node, "function"))
    elif node.type in JS_CLASS_NODES:
        name = _field_text(node, "name") or "anonymous"
        qualified = _join_name(path, class_stack + [name])
        parsed.symbols.append(
            _symbol(repo_id, path, "Class", name, qualified, node, source, None)
        )
        return class_stack + [name], []
    elif node.type == "variable_declarator" or node.type in JS_FIELD_NODES:
        if not _binds_function(node):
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
        name = _field_text(node, "name") or "anonymous"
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
) -> Symbol:
    text = _node_text(node)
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
    )


def _python_doc(node: Node) -> str | None:
    body = node.child_by_field_name("body")
    if body is None:
        return None
    for child in body.named_children:
        if child.type == "docstring":
            return _node_text(child).strip().strip("\"'")
        if child.type == "expression_statement" and child.named_children:
            first = child.named_children[0]
            if first.type == "string":
                return _node_text(first).strip().strip("\"'")
        break
    return None


def _raw_import(path: str, node: Node, name: str | None = None) -> RawImport:
    return RawImport(
        file_path=path,
        line=node.start_point.row + 1,
        text=_node_text(node).strip(),
        name=name or _import_name(node),
    )


def _raw_call(path: str, node: Node, field: str) -> RawCall:
    target = node.child_by_field_name(field)
    return RawCall(
        file_path=path,
        line=node.start_point.row + 1,
        text=_node_text(node).strip(),
        name=_node_text(target).strip() if target is not None else None,
    )


def _import_name(node: Node) -> str | None:
    for field in ("module_name", "source", "name"):
        child = node.child_by_field_name(field)
        if child is not None:
            return _node_text(child).strip().strip("\"'")
    return None


def _script_language(script_element: Node) -> str:
    start = _first_child(script_element, "start_tag")
    if start is None:
        return "javascript"
    attrs = " ".join(_node_text(child).lower() for child in start.named_children)
    if "typescript" in attrs or 'lang="ts"' in attrs or "lang='ts'" in attrs:
        return "typescript"
    return "javascript"


def _shift_symbols(symbols: list[Symbol], line_offset: int) -> list[Symbol]:
    shifted: list[Symbol] = []
    for symbol in symbols:
        if symbol.kind == "File":
            continue
        shifted.append(
            Symbol(
                id=symbol.id,
                repo_id=symbol.repo_id,
                kind=symbol.kind,
                name=symbol.name,
                qualified_name=symbol.qualified_name,
                file_path=symbol.file_path,
                start_line=symbol.start_line + line_offset,
                end_line=symbol.end_line + line_offset,
                signature=symbol.signature,
                docstring=symbol.docstring,
                source=symbol.source,
                context_start_line=symbol.context_start_line + line_offset,
            )
        )
    return shifted


def _shift_imports(items: list[RawImport], line_offset: int) -> list[RawImport]:
    return [
        RawImport(
            file_path=item.file_path,
            line=item.line + line_offset,
            text=item.text,
            name=item.name,
        )
        for item in items
    ]


def _shift_calls(items: list[RawCall], line_offset: int) -> list[RawCall]:
    return [
        RawCall(
            file_path=item.file_path,
            line=item.line + line_offset,
            text=item.text,
            name=item.name,
        )
        for item in items
    ]


def _join_name(path: str, parts: list[str]) -> str:
    return f"{path}::{'.'.join(parts)}"


def _binds_function(node: Node) -> bool:
    value = node.child_by_field_name("value")
    while value is not None:
        if value.type in {"parenthesized_expression", "as_expression", "satisfies_expression"}:
            inner = [child for child in value.named_children if child.type != "type_identifier"]
            value = inner[0] if inner else None
        elif value.type == "call_expression" and _is_wrapper_call(value):
            arguments = value.child_by_field_name("arguments")
            value = None if arguments is None else next(iter(arguments.named_children), None)
        else:
            return value.type in JS_FUNCTION_VALUES
    return False


def _is_wrapper_call(node: Node) -> bool:
    callee = node.child_by_field_name("function")
    if callee is None:
        return False
    name = _node_text(callee).strip()
    return name in JS_WRAPPERS or name.removeprefix("React.") in JS_WRAPPERS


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
    return _node_text(child).strip() or None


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


def _field_text(node: Node, field: str) -> str | None:
    child = node.child_by_field_name(field)
    if child is None:
        return None
    return _node_text(child).strip() or None


def _node_text(node: Node) -> str:
    text = node.text
    if text is None:
        return ""
    if isinstance(text, bytes):
        return text.decode("utf-8", errors="replace")
    return str(text)


def _first_child(node: Node, node_type: str) -> Node | None:
    for child in node.named_children:
        if child.type == node_type:
            return child
    return None


def _walk(node: Node) -> list[Node]:
    found = [node]
    for child in node.named_children:
        found.extend(_walk(child))
    return found
