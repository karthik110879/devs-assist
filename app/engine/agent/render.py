"""Turn retrieval results into capped text for a model.

Everything here comes from an ingested repo, so it is untrusted. Source lines always follow a line
number, and names lose their control characters and follow our own text. Repo text can therefore
never start a line and pass for a header or an evidence id.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from app.engine.agent.evidence import EvidenceRegistry, Shown
from app.engine.retrieval.graph import GraphEdge, GraphNode, GraphPath, GraphWalk
from app.engine.retrieval.overview import RepoOverview
from app.engine.retrieval.references import Reference, ReferenceList
from app.engine.retrieval.scope import PinnedRepo
from app.engine.retrieval.search import PREVIEW_LINE_CHARS, SearchHit, SymbolMatch
from app.engine.retrieval.source import FileListing, GrepResult, SourceLines, SourceText

# Kept free for the notes that say what was cut.
NOTE_CHARS = 1_000
MAX_NOTE_CHARS = 450
MAX_LINE_CHARS = 500
MAX_INLINE_CHARS = 200
MAX_LISTED_NAMES = 5
MAX_LISTED_LINES = 5

# Control characters, line separators, and marks that reorder text on screen.
_UNSAFE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
_ORIGINS = {
    "graph_exact": "Links in the graph, exact:",
    "graph_heuristic": "Links in the graph, guessed from the name or a framework convention:",
    "text": "Same word in the text, not linked in the graph (may be something else):",
}


def safe_name(value: object) -> str:
    return _UNSAFE.sub("", str(value).replace("\t", " "))


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[: limit - 3]}..."


def name_list(names: Iterable[str], limit: int = MAX_LISTED_NAMES) -> str:
    found = [safe_name(name) for name in names]
    more = f" and {len(found) - limit} more" if len(found) > limit else ""
    return ", ".join(found[:limit]) + more


class Page:
    """Text for one tool result. It stops at the limit and cites only what fits."""

    def __init__(
        self, evidence: EvidenceRegistry, limit: int, aliases: Mapping[PinnedRepo, str]
    ) -> None:
        self.new_evidence = 0
        self.cited: dict[str, None] = {}
        self._evidence = evidence
        self._limit = limit
        self._aliases = aliases
        self._room = limit - NOTE_CHARS
        self._lines: list[str] = []
        self._notes: list[str] = []

    @property
    def room(self) -> int:
        return self._room

    @property
    def text(self) -> str:
        return "\n".join([*self._lines, *self._notes])[: self._limit]

    def add(self, line: str) -> bool:
        """Add one line of our own text, unless the page is full."""
        if len(line) >= self._room:
            return False
        self._lines.append(line)
        self._room -= len(line) + 1
        return True

    def add_list(self, title: str, items: Sequence[str]) -> None:
        """Add `title: a, b, c` with as many items as fit."""
        if not items:
            return
        room = self._room - len(title) - 40
        shown: list[str] = []
        for item in items:
            room -= len(item) + 2
            if room < 0:
                break
            shown.append(item)
        rest = len(items) - len(shown)
        more = f", and {rest} more" if rest and shown else f"{rest} not shown" if rest else ""
        self.add(f"{title}: {', '.join(shown)}{more}")

    def note(self, text: str) -> None:
        """Say what is missing. Notes have their own room, so a full page still gets them."""
        self._notes.append(f"Note: {clip(text, MAX_NOTE_CHARS)}")

    def cite(
        self,
        repo: PinnedRepo,
        path: str,
        start: int,
        end: int,
        symbol: str | None = None,
        shown: Shown = "code",
    ) -> str:
        before = len(self._evidence)
        found = self._evidence.add(repo, path, start, end, symbol, shown)
        self.new_evidence += len(self._evidence) - before
        self.cited[found.id] = None
        return found.id

    def place(self, repo: PinnedRepo, path: str) -> str:
        """The path, after the repo alias when the query covers two repos."""
        alias = f"[{self._aliases[repo]}] " if len(self._aliases) > 1 else ""
        return f"{alias}{safe_name(path)}"

    def add_code(
        self,
        repo: PinnedRepo,
        path: str,
        start: int,
        lines: Sequence[str],
        *,
        symbol: str | None = None,
        about: str = "",
    ) -> int:
        """Add numbered lines under one evidence id. Return how many of them fit."""
        place = self.place(repo, path)
        room = self._room - len(place) - len(about) - 40
        shown: list[str] = []
        for text in number_lines(start, lines):
            room -= len(text) + 1
            if room < 0:
                break
            shown.append(text)
        if not shown:
            return 0
        end = start + len(shown) - 1
        evidence_id = self.cite(repo, path, start, end, symbol)
        self.add(f"{evidence_id} {place}:{_span(start, end)}{about}")
        for text in shown:
            self.add(text)
        return len(shown)

    def add_line(
        self,
        before: str,
        repo: PinnedRepo,
        path: str,
        line: int,
        text: str,
        symbol: str | None = None,
        shown: Shown = "code",
    ) -> bool:
        """Add one source line after our own text, as `before E4 12| source`."""
        source = _source(text, MAX_INLINE_CHARS)
        if len(before) + len(source) + 30 >= self._room:
            return False
        evidence_id = self.cite(repo, path, line, line, symbol, shown)
        return self.add(f"{before}{evidence_id} {line}| {source}")


def number_lines(start: int, lines: Sequence[str]) -> list[str]:
    width = len(str(start + len(lines)))
    return [
        f"{number:>{width}}| {_source(line, MAX_LINE_CHARS)}"
        for number, line in enumerate(lines, start=start)
    ]


def _source(line: str, limit: int) -> str:
    text = _UNSAFE.sub("\ufffd", line.rstrip("\r"))
    return text if len(text) <= limit else f"{text[:limit]}... [line shortened]"


def _span(start: int, end: int) -> str:
    return str(start) if start == end else f"{start}-{end}"


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _inside(path: str, symbol: str | None) -> str:
    """The symbol around a line. The path is already on the page, so it is not repeated."""
    if symbol is None or symbol == path:
        return ""
    return f" in {safe_name(symbol.removeprefix(f'{path}::'))}"


def _about(kind: str, start: int | None, end: int | None) -> str:
    if start is None or end is None:
        return kind
    return f"{kind}, line{'' if start == end else 's'} {_span(start, end)}"


def render_overview(page: Page, overview: RepoOverview, line_counts: Mapping[str, int]) -> None:
    repo = overview.repo
    commit = f" at commit {safe_name(repo.commit_sha)[:12]}" if repo.commit_sha else ""
    where = f", directory {safe_name(overview.directory)}" if overview.directory else ""
    page.add(f"{safe_name(repo.name)}{commit}{where}: {_count(overview.file_count, 'file')}")
    page.add_list(
        "Languages",
        [
            f"{safe_name(item.language)} ({_count(item.files, 'file')}, "
            f"{_count(item.lines, 'line')})"
            for item in overview.languages
        ],
    )
    frameworks = [name for manifest in overview.manifests for name in manifest.frameworks]
    page.add_list("Frameworks", list(dict.fromkeys(frameworks)))
    page.add_list("Entry points", [safe_name(path) for path in overview.entry_points])
    page.add_list(
        "Most linked symbols",
        [f"{safe_name(item.name)} ({_count(item.links, 'link')})" for item in overview.key_symbols],
    )
    page.add_list(
        "Files per directory",
        [f"{safe_name(path)} {count}" for path, count in overview.directories],
    )
    if overview.directories_truncated:
        page.note("Some directories are not listed. Pass `directory` to see one in detail.")
    page.add_list(
        "Not stored, so no tool can see them",
        [f"{safe_name(name)} ({count})" for name, count in list(overview.skipped.items())[:20]],
    )
    unlisted: list[str] = []
    for manifest in overview.manifests:
        lines = line_counts.get(manifest.path, 0)
        packages = [
            clip(safe_name(f"{name} {version}".strip()), 80)
            for name, version in manifest.dependencies.items()
        ]
        if not packages or lines < 1:
            page.add(f"Dependency file with nothing readable in it: {safe_name(manifest.path)}")
        elif page.room < 300:
            unlisted.append(manifest.path)
        else:
            # The packages come from anywhere in the file, so the id covers all of it.
            # The lines themselves are not shown, so this does not count as reading the file.
            evidence_id = page.cite(repo, manifest.path, 1, lines, shown="listed")
            page.add_list(f"{evidence_id} Dependencies in {safe_name(manifest.path)}", packages)
    if unlisted:
        page.note(f"Dependencies not shown: {name_list(unlisted)}")
    if overview.manifests_truncated:
        page.note("There are more dependency files. Find them with list_files.")


def render_files(page: Page, listing: FileListing, offset: int) -> int:
    """Return how many files were listed."""
    page.add(f"{_count(listing.total, 'file')} matched")
    shown = 0
    for item in listing.files:
        lines = _count(item.line_count, "line")
        if not page.add(f"- {safe_name(item.path)} ({safe_name(item.language)}, {lines})"):
            break
        shown += 1
    following = offset + shown
    if following < listing.total:
        page.note(f"Files {offset + 1}-{following} are listed. Continue with offset={following}.")
    return shown


def render_hits(page: Page, hits: Sequence[SearchHit]) -> int:
    """Return how many hits were shown."""
    for position, hit in enumerate(hits):
        kind = _about(hit.kind, hit.start_line, hit.end_line)
        about = f"{_inside(hit.path, hit.name)} ({kind}{', name match' if hit.exact else ''})"
        lines = [f"{line}..." if len(line) == PREVIEW_LINE_CHARS else line for line in hit.preview]
        symbol = None if hit.name == hit.path else hit.name
        fits = (
            page.add_code(hit.repo, hit.path, hit.preview_line, lines, symbol=symbol, about=about)
            if lines
            else page.add(f"- {page.place(hit.repo, hit.path)}{about}")
        )
        if not fits:
            page.note(f"{len(hits) - position} results did not fit. Narrow the query or path.")
            return position
    return len(hits)


def render_grep(page: Page, repo: PinnedRepo, found: GrepResult) -> int:
    """Return how many matches were shown."""
    group: tuple[str, str | None] | None = None
    for position, match in enumerate(found.matches):
        if group != (match.path, match.symbol):
            group = (match.path, match.symbol)
            page.add(f"- {safe_name(match.path)}{_inside(match.path, match.symbol)}")
        if not page.add_line("  ", repo, match.path, match.line, match.text, match.symbol):
            rest = len(found.matches) - position
            page.note(f"{rest} matches did not fit. Narrow the pattern or path.")
            return position
    return len(found.matches)


def render_symbols(
    page: Page,
    repo: PinnedRepo,
    matches: Sequence[SymbolMatch],
    texts: Mapping[str, SourceText],
) -> int:
    """Return how many symbols were shown."""
    exact: bool | None = None
    for position, match in enumerate(matches):
        if exact != match.exact:
            exact = match.exact
            page.add("Exact matches:" if exact else "Similar names:")
        about = _about(match.kind, match.start_line, match.end_line)
        if not page.add(f"- {safe_name(match.name)} ({about})"):
            page.note(f"{len(matches) - position} symbols did not fit. Use a longer name.")
            return position
        line = _line(texts, match.path, match.start_line)
        if line is not None and match.start_line is not None and match.kind != "File":
            page.add_line("    ", repo, match.path, match.start_line, line, match.name)
    return len(matches)


def render_lines(page: Page, repo: PinnedRepo, found: SourceLines, symbol: str | None) -> int:
    """Add a read range and return the last line shown, or the line before it if none fit."""
    about = f"{_inside(found.path, symbol)} (file has {_count(found.line_count, 'line')})"
    shown = page.add_code(
        repo,
        found.path,
        found.start_line,
        found.lines,
        symbol=None if symbol == found.path else symbol,
        about=about,
    )
    return found.start_line + shown - 1


def render_references(page: Page, repo: PinnedRepo, name: str, found: ReferenceList) -> int:
    """Return how many references were shown."""
    origin: str | None = None
    for position, item in enumerate(found.references):
        if origin != item.origin:
            origin = item.origin
            page.add(_ORIGINS[origin])
        before = f"  {_reference_label(item, name)}  "
        # A text match is only a line of source, as in grep. It proves no link.
        shown = "code" if item.origin == "text" else item.origin
        if not page.add_line(before, repo, item.path, item.line, item.text, item.symbol, shown):
            rest = len(found.references) - position
            page.note(f"{rest} references did not fit. Use grep_code with a path to see them.")
            return position
    return len(found.references)


def _reference_label(item: Reference, name: str) -> str:
    kind = "" if item.kind is None else f"{item.kind}{f' ({item.via})' if item.via else ''} from "
    target = "" if item.target == name else f" to {safe_name(item.target)}"
    return f"{safe_name(kind)}{safe_name(item.symbol or item.path)}{target}"


@dataclass
class _Link:
    """Every edge between two symbols with the same meaning, shown as one line."""

    edge: GraphEdge
    lines: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class _Row:
    level: int
    before: str
    link: _Link | None


def render_walk(
    page: Page,
    repo: PinnedRepo,
    walk: GraphWalk,
    starts: Sequence[str],
    hops: int,
    texts: Mapping[str, SourceText],
    *,
    show_unresolved: bool,
) -> None:
    """Draw the walk as a tree, leaving out the deepest levels if it does not fit."""
    nodes = {node.name: node for node in walk.nodes}
    rows = _tree(walk, nodes, starts, hops if show_unresolved else 0)
    deepest = max(row.level for row in rows)
    level = deepest
    while level > 1 and _size(rows, level, nodes, texts) >= page.room:
        level -= 1
    left_out = 0
    for row in rows:
        if row.level > level or left_out:
            left_out += row.level <= level
        elif not _add_row(page, repo, row, nodes, texts):
            left_out = 1
    if level < deepest:
        page.note(f"Links after hop {level} did not fit. Start from one of these symbols to go on.")
    if left_out:
        page.note(f"{left_out} more lines did not fit. Use one start symbol or fewer edge types.")
    if walk.cut_nodes:
        page.note(f"These have more links than shown: {name_list(walk.cut_nodes)}")
    if walk.node_limit_reached:
        page.note(f"The walk stopped at {len(walk.nodes)} symbols. Use fewer hops.")


def render_path(
    page: Page, repo: PinnedRepo, path: GraphPath, texts: Mapping[str, SourceText]
) -> None:
    nodes = {node.name: node for node in path.nodes}
    page.add(_node_label(path.nodes[0]))
    for depth, edge in enumerate(path.edges, start=1):
        link = _Link(edge, [] if edge.line is None else [edge.line])
        before = f"{'  ' * depth}-> {_link_label(link, nodes[edge.to_name])}"
        _add_row(page, repo, _Row(depth, before, link), nodes, texts)


def _tree(
    walk: GraphWalk, nodes: Mapping[str, GraphNode], starts: Sequence[str], unresolved_to: int
) -> list[_Row]:
    """List each symbol once with its links. Later links to it only name it."""
    links: dict[tuple[str, str, str, str | None, str | None], _Link] = {}
    for edge in walk.edges:
        key = (edge.from_name, edge.to_name, edge.kind, edge.via, edge.resolution)
        link = links.setdefault(key, _Link(edge))
        if edge.line is not None and edge.line not in link.lines:
            link.lines.append(edge.line)

    by_owner: dict[str, list[tuple[_Link, str]]] = {}
    linked: set[str] = set()
    for link in links.values():
        start, end = link.edge.from_name, link.edge.to_name
        # The end nearer to the start symbols is the one the walk came from.
        owner, other = (end, start) if nodes[end].depth < nodes[start].depth else (start, end)
        by_owner.setdefault(owner, []).append((link, other))
        if link.edge.kind != "DEFINES":
            linked.update((start, end))

    # Decide each symbol's place level by level, so it sits as near to the top as possible.
    placed = set(starts)
    children: dict[str, list[tuple[_Link, str, bool]]] = {}
    queue = list(dict.fromkeys(starts))
    for owner in queue:
        for link, other in by_owner.get(owner, []):
            first = other not in placed
            if first:
                placed.add(other)
                queue.append(other)
            children.setdefault(owner, []).append((link, other, first))

    rows: list[_Row] = []

    def visit(name: str, indent: str) -> None:
        node = nodes[name]
        if node.unresolved_calls and node.depth < unresolved_to:
            calls = name_list(node.unresolved_calls)
            rows.append(_Row(node.depth, f"{indent}calls with an unknown target: {calls}", None))
        idle = 0
        for link, other, first in children.get(name, []):
            is_start_method = link.edge.kind == "DEFINES" and nodes[other].depth == 0
            has_gaps = unresolved_to > 0 and nodes[other].unresolved_calls
            if is_start_method and other not in linked and not has_gaps:
                idle += 1
                continue
            arrow = "->" if link.edge.from_name == name else "<-"
            seen = "" if first else " (listed elsewhere)"
            before = f"{indent}{arrow} {_link_label(link, nodes[other])}{seen}"
            rows.append(_Row(max(node.depth, nodes[other].depth), before, link))
            if first:
                visit(other, f"{indent}  ")
        if idle:
            rows.append(
                _Row(node.depth, f"{indent}{_count(idle, 'method')} without such links", None)
            )

    for name in dict.fromkeys(starts):
        rows.append(_Row(0, _node_label(nodes[name]), None))
        before = len(rows)
        visit(name, "  ")
        if len(rows) == before:
            rows.append(_Row(0, "  no links found", None))
    return rows


def _node_label(node: GraphNode) -> str:
    return f"- {safe_name(node.name)} ({_about(node.kind, node.start_line, node.end_line)})"


def _link_label(link: _Link, other: GraphNode) -> str:
    edge = link.edge
    via = f" ({safe_name(edge.via)})" if edge.via else ""
    outside = " (outside the repo)" if other.kind == "ExternalModule" else ""
    return f"{edge.kind}{via} {edge.resolution or 'unknown'} {safe_name(other.name)}{outside}"


def _add_row(
    page: Page,
    repo: PinnedRepo,
    row: _Row,
    nodes: Mapping[str, GraphNode],
    texts: Mapping[str, SourceText],
) -> bool:
    before, source = _row_parts(row, nodes, texts)
    if source is None:
        return page.add(before)
    path, line, text, symbol = source
    is_exact = row.link is not None and row.link.edge.resolution == "exact"
    shown = "graph_exact" if is_exact else "graph_heuristic"
    return page.add_line(f"{before}  ", repo, path, line, text, symbol, shown)


def _row_parts(
    row: _Row, nodes: Mapping[str, GraphNode], texts: Mapping[str, SourceText]
) -> tuple[str, tuple[str, int, str, str | None] | None]:
    """The row's own text, and the source line that proves its link."""
    if row.link is None or not row.link.lines:
        return row.before, None
    # A link is always written in the file of the symbol it starts from.
    start = nodes[row.link.edge.from_name]
    line, *more = row.link.lines
    also = f" (+{len(more)} more: {_line_list(more)})" if more else ""
    text = _line(texts, start.path, line)
    if start.path is None or text is None:
        return f"{row.before} line {line}{also}", None
    symbol = None if start.name == start.path else start.name
    return f"{row.before}{also}", (start.path, line, text.strip(), symbol)


def _line_list(lines: Sequence[int]) -> str:
    shown = ", ".join(str(line) for line in lines[:MAX_LISTED_LINES])
    return f"{shown}, ..." if len(lines) > MAX_LISTED_LINES else shown


def _line(texts: Mapping[str, SourceText], path: str | None, line: int | None) -> str | None:
    text = texts.get(path or "")
    if text is None or line is None or not 1 <= line <= len(text.lines):
        return None
    return text.lines[line - 1]


def _size(
    rows: Iterable[_Row],
    level: int,
    nodes: Mapping[str, GraphNode],
    texts: Mapping[str, SourceText],
) -> int:
    """Roughly how many characters the rows down to this level need."""
    total = 0
    for row in rows:
        if row.level <= level:
            before, source = _row_parts(row, nodes, texts)
            total += len(before) + 1
            if source is not None:
                total += min(len(source[2]), MAX_INLINE_CHARS) + 30
    return total
