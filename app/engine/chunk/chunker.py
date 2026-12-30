from collections import Counter

from app.engine.chunk.model import ChunkKind, ChunkResult, CodeChunk
from app.engine.graph.schema import chunk_node_id
from app.engine.parse.model import ParsedFile, ParseResult, Symbol

SIGNATURE_CHARS = 200
CLOSERS = frozenset({"}", "]", ")", "};", "});", "end"})
Unit = tuple[int, str]


def chunk_repo(parse_result: ParseResult, max_chars: int) -> ChunkResult:
    if max_chars < 1:
        raise ValueError("Chunk size must be a positive number of characters")
    result = ChunkResult()
    for item in parse_result.files:
        if not item.skipped:
            result.chunks.extend(_chunk_file(item, max_chars))
    return result


def _chunk_file(item: ParsedFile, max_chars: int) -> list[CodeChunk]:
    file_symbol = next((symbol for symbol in item.symbols if symbol.kind == "File"), None)
    if file_symbol is None:
        return []
    lines = file_symbol.source.split("\n")
    symbols = [symbol for symbol in item.symbols if symbol.kind != "File"]
    drafts: list[tuple[ChunkKind, str, str, str | None, list[Unit]]] = []

    for symbol in symbols:
        if symbol.kind in {"Function", "Method"}:
            units = _symbol_units(symbol, lines, symbols)
            drafts.append(
                ("function", symbol.qualified_name, symbol.id, symbol.signature, units)
            )

    for symbol in symbols:
        if symbol.kind != "Class":
            continue
        units = _class_units(symbol, lines, symbols)
        if units:
            drafts.append(("class", symbol.qualified_name, symbol.id, symbol.signature, units))

    # A one-line function shares its line with others, so its chunk may hold only part of it.
    held = {(line, text.strip()) for _, _, _, _, units in drafts for line, text in units}
    module_units = _module_units(lines, symbols, held)
    if module_units:
        drafts.append(("module", item.path, file_symbol.id, None, module_units))

    chunks: list[CodeChunk] = []
    ordinals: Counter[tuple[str, int, int]] = Counter()
    for kind, owner, symbol_id, signature, units in drafts:
        header = None if kind == "module" or not signature else signature[:SIGNATURE_CHARS]
        for part, piece in enumerate(_split(units, max_chars, header)):
            start_line, end_line = piece[0][0], piece[-1][0]
            key = (owner, start_line, end_line)
            ordinal = ordinals[key]
            ordinals[key] += 1
            chunks.append(
                CodeChunk(
                    id=chunk_node_id(
                        file_symbol.repo_id, owner, start_line, end_line, ordinal
                    ),
                    repo_id=file_symbol.repo_id,
                    kind=kind,
                    file_path=item.path,
                    file_id=file_symbol.id,
                    symbol_id=symbol_id,
                    start_line=start_line,
                    end_line=end_line,
                    part=part,
                    text=_piece_text(piece, part, header),
                )
            )
    return chunks


def _symbol_units(symbol: Symbol, lines: list[str], symbols: list[Symbol]) -> list[Unit]:
    shared = any(
        other is not symbol
        and (
            other.start_line in {symbol.context_start_line, symbol.start_line, symbol.end_line}
            or other.end_line in {symbol.context_start_line, symbol.start_line, symbol.end_line}
        )
        for other in symbols
    )
    if not shared:
        return [
            (line, lines[line - 1])
            for line in range(symbol.context_start_line, symbol.end_line + 1)
            if line - 1 < len(lines)
        ]
    units = [
        (line, lines[line - 1])
        for line in range(symbol.context_start_line, symbol.start_line)
        if line - 1 < len(lines)
    ]
    for offset, text in enumerate(symbol.source.split("\n")):
        units.append((symbol.start_line + offset, text))
    return units


def _class_units(symbol: Symbol, lines: list[str], symbols: list[Symbol]) -> list[Unit]:
    covered = {
        line
        for other in symbols
        if other is not symbol and _inside(symbol, other)
        for line in range(other.context_start_line, other.end_line + 1)
    }
    kept = [
        line
        for line in range(symbol.context_start_line, symbol.end_line + 1)
        if line not in covered and line - 1 < len(lines)
    ]
    has_member = any(other is not symbol and _inside(symbol, other) for other in symbols)
    body = [
        lines[line - 1]
        for line in kept
        if line not in {symbol.start_line, symbol.end_line} and lines[line - 1].strip()
    ]
    if has_member and not body:
        return []
    if not any(lines[line - 1].strip() for line in kept):
        return []
    return [(line, lines[line - 1]) for line in kept]


def _module_units(
    lines: list[str], symbols: list[Symbol], held: set[tuple[int, str]]
) -> list[Unit]:
    covered: set[int] = set()
    bounds: Counter[int] = Counter()
    for symbol in symbols:
        covered.update(range(symbol.context_start_line, symbol.end_line + 1))
        for line in {symbol.context_start_line, symbol.start_line, symbol.end_line}:
            bounds[line] += 1
    shared = {line for line, count in bounds.items() if count > 1}
    units = []
    for number, text in enumerate(lines, start=1):
        partly_held = number in shared and (number, text.strip()) not in held
        if number not in covered or partly_held:
            units.append((number, text))
    if not any(text.strip() for _, text in units):
        return []
    return units


def _inside(outer: Symbol, inner: Symbol) -> bool:
    return outer.start_line <= inner.start_line and inner.end_line <= outer.end_line


def _split(units: list[Unit], max_chars: int, header: str | None) -> list[list[Unit]]:
    pieces: list[list[Unit]] = []
    pending = list(units)
    while pending:
        budget = max_chars if not pieces or header is None else max_chars - len(header) - 1
        budget = max(budget, 1)
        if len(pending[0][1]) > budget:
            line, text = pending[0]
            pieces.append([(line, text[:budget])])
            pending[0] = (line, text[budget:])
            continue
        end = _piece_end(pending, budget)
        pieces.append(pending[:end])
        pending = pending[end:]
    return pieces


def _piece_end(units: list[Unit], budget: int) -> int:
    end = 0
    size = 0
    while end < len(units) and len(units[end][1]) <= budget:
        extra = len(units[end][1]) + (1 if end else 0)
        if size + extra > budget:
            break
        size += extra
        end += 1
    if end == len(units):
        return end
    cut = _preferred_cut(units, end)
    return cut if cut else end


def _preferred_cut(units: list[Unit], end: int) -> int:
    half = end // 2
    best = 0
    best_indent: int | None = None
    for index in range(max(half, 1), end):
        text = units[index][1]
        if text.strip() in CLOSERS:
            continue
        indent = len(text) - len(text.lstrip(" \t"))
        if best_indent is None or indent < best_indent:
            best = index
            best_indent = indent
    return best


def _piece_text(piece: list[Unit], part: int, header: str | None) -> str:
    text = "\n".join(unit[1] for unit in piece)
    if part == 0 or header is None:
        return text
    return f"{header}\n{text}"
