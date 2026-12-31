"""Find uses of a symbol from the graph and from the text."""

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from neo4j import AsyncDriver

from app.engine.retrieval.graph import DEFAULT_EDGES, explore
from app.engine.retrieval.scope import PinnedRepo
from app.engine.retrieval.source import GrepMatch, SourceReader, grep

Origin = Literal["graph_exact", "graph_heuristic", "text"]

# High enough for the most used symbols, which had up to 28 calling files when measured.
CALLER_FAN_OUT = 100
MAX_CALLER_NODES = 500

_ORDER = {"graph_exact": 0, "graph_heuristic": 1, "text": 2}


@dataclass(frozen=True)
class Reference:
    """`target` differs from the requested symbol when a method of the requested class is used."""

    path: str
    line: int
    symbol: str | None
    origin: Origin
    target: str
    kind: str | None
    via: str | None
    text: str


@dataclass(frozen=True)
class ReferenceList:
    references: tuple[Reference, ...]
    truncated: bool


@dataclass(frozen=True)
class Caller:
    """A graph link to `target`. It is a guess unless `is_exact`."""

    path: str
    line: int | None
    symbol: str | None
    target: str
    is_exact: bool


async def find_callers(
    driver: AsyncDriver | None,
    database: str,
    repo: PinnedRepo,
    names: Sequence[str],
    *,
    include_imports: bool = False,
) -> tuple[tuple[Caller, ...], bool]:
    """List what uses the symbols, confirmed links first, and whether the list was cut short.

    The methods of a class count as part of it. Calls the graph missed are not in the list.
    """
    walk = await explore(
        driver,
        database,
        repo,
        names,
        direction="in",
        edge_kinds=(*DEFAULT_EDGES, "IMPORTS") if include_imports else DEFAULT_EDGES,
        fan_out=CALLER_FAN_OUT,
        max_nodes=MAX_CALLER_NODES,
    )
    nodes = {node.name: node for node in walk.nodes}
    callers = {
        Caller(
            str(nodes[edge.from_name].path),
            edge.line,
            None if edge.from_name == nodes[edge.from_name].path else edge.from_name,
            edge.to_name,
            edge.resolution == "exact",
        )
        for edge in walk.edges
        if edge.kind != "DEFINES" and nodes[edge.from_name].path is not None
    }
    ordered = sorted(
        callers, key=lambda item: (not item.is_exact, item.path, item.line or 0, item.target)
    )
    return tuple(ordered), bool(walk.cut_nodes) or walk.node_limit_reached


async def find_references(
    reader: SourceReader,
    driver: AsyncDriver | None,
    database: str,
    repo: PinnedRepo,
    name: str,
    *,
    limit: int = 50,
) -> ReferenceList:
    """List incoming graph links, then whole-word text matches the graph does not cover."""
    short_name = re.split(r"\.|::|/", name)[-1] if "::" in name else name.rpartition("/")[2]
    # `\b` fails after names such as `save!`.
    pattern = rf"(?<!\w){re.escape(short_name)}(?!\w)"
    walk, matches = await asyncio.gather(
        explore(
            driver, database, repo, [name], direction="in", fan_out=limit, max_nodes=limit * 2
        ),
        # Lines covered by the graph are dropped below, so read enough to fill the limit.
        grep(reader, driver, database, repo, pattern, is_regex=True, limit=limit * 2),
    )
    nodes = {node.name: node for node in walk.nodes}
    links = [
        edge
        for edge in walk.edges
        if edge.kind != "DEFINES" and nodes[edge.from_name].path is not None and edge.line
    ]
    paths = {str(nodes[edge.from_name].path) for edge in links}
    texts = await reader.load(repo, paths)

    found: dict[tuple[str, int, str], Reference] = {}
    for edge in links:
        path, line = str(nodes[edge.from_name].path), edge.line or 1
        lines = texts[path].lines if path in texts else []
        origin: Origin = "graph_exact" if edge.resolution == "exact" else "graph_heuristic"
        reference = Reference(
            path=path,
            line=line,
            symbol=None if edge.from_name == path else edge.from_name,
            origin=origin,
            target=edge.to_name,
            kind=edge.kind,
            via=edge.via,
            text=lines[line - 1].strip() if line <= len(lines) else "",
        )
        found.setdefault((path, line, edge.to_name), reference)

    covered = {(path, line) for path, line, _ in found}
    definition = _definition_line(nodes[name].path, nodes[name].start_line, matches.matches)
    for match in matches.matches:
        place = (match.path, match.line)
        if place in covered or place == definition:
            continue
        found[(*place, name)] = Reference(
            match.path, match.line, match.symbol, "text", name, None, None, match.text.strip()
        )
    ordered = sorted(found.values(), key=lambda item: (_ORDER[item.origin], item.path, item.line))
    return ReferenceList(
        references=tuple(ordered[:limit]),
        truncated=len(ordered) > limit
        or matches.truncated
        or bool(walk.cut_nodes)
        or walk.node_limit_reached,
    )


def _definition_line(
    path: str | None, start_line: int | None, matches: Sequence[GrepMatch]
) -> tuple[str, int] | None:
    """The first mention inside a symbol is its own name. Decorators can come before it."""
    if path is None or start_line is None:
        return None
    lines = [match.line for match in matches if match.path == path and match.line >= start_line]
    return (path, min(lines)) if lines else None
