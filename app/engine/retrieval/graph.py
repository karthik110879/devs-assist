"""Bounded walks over one repo's relationships."""

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from neo4j import AsyncDriver

from app.engine.graph.schema import SYMBOL_LABELS, symbol_node_id
from app.engine.graph.writer import EDGE_KINDS
from app.engine.retrieval.errors import SymbolNotFound
from app.engine.retrieval.index import read_rows
from app.engine.retrieval.scope import PinnedRepo

Direction = Literal["out", "in", "both"]

DEFAULT_EDGES = ("CALLS", "REFERENCES", "INHERITS")
MAX_HOPS = 4
MAX_PATH_HOPS = 6
MAX_FAN_OUT = 25
MAX_NODES = 100
MAX_CLASS_METHODS = 50

_SYMBOLS = "|".join(SYMBOL_LABELS)
_ARROWS = {"out": ("-", "->"), "in": ("<-", "-"), "both": ("-", "-")}


def _node_fields(node: str) -> str:
    return f"""
    {node}.id AS id, labels({node})[0] AS kind,
    coalesce({node}.qualified_name, {node}.path, {node}.name) AS name,
    coalesce({node}.file_path, {node}.path) AS path,
    {node}.start_line AS start_line, {node}.end_line AS end_line,
    {node}.unresolved_calls AS unresolved_calls
    """


START_NODES = f"""
UNWIND $ids AS id
MATCH (n:{_SYMBOLS} {{id: id}})
WHERE n.repo_id = $repo_id
RETURN {_node_fields("n")}
"""
CLASS_METHODS = f"""
UNWIND $ids AS id
MATCH (c:Class {{id: id}})-[r:DEFINES]->(n:Method)
WHERE n.repo_id = $repo_id
RETURN c.id AS class_id, r.line AS line, r.resolution AS resolution, {_node_fields("n")}
ORDER BY start_line, id
LIMIT $limit
"""
# Among the shortest paths, the one with the fewest guessed links wins.
SHORTEST_PATH = f"""
MATCH (a:{_SYMBOLS})
WHERE a.id IN $from_ids AND a.repo_id = $repo_id
MATCH (b:{_SYMBOLS})
WHERE b.id IN $to_ids AND b.repo_id = $repo_id AND a <> b
MATCH p = allShortestPaths((a)-[:{"|".join(DEFAULT_EDGES)}*1..{MAX_PATH_HOPS}]->(b))
WITH p, size([r IN relationships(p) WHERE r.resolution <> 'exact']) AS guesses
ORDER BY length(p), guesses, [n IN nodes(p) | n.id]
LIMIT 1
UNWIND range(0, length(p)) AS position
WITH nodes(p)[position] AS n, position,
     CASE WHEN position = 0 THEN null ELSE relationships(p)[position - 1] END AS r
RETURN {_node_fields("n")}, type(r) AS edge_kind, r.via AS via, r.line AS line,
       r.resolution AS resolution
ORDER BY position
"""


@dataclass(frozen=True)
class GraphNode:
    """`unresolved_calls` names calls whose target is unknown, so the walk may be incomplete."""

    name: str
    kind: str
    path: str | None
    start_line: int | None
    end_line: int | None
    depth: int
    unresolved_calls: tuple[str, ...]


@dataclass(frozen=True)
class GraphEdge:
    from_name: str
    to_name: str
    kind: str
    via: str | None
    line: int | None
    resolution: str | None


@dataclass(frozen=True)
class GraphWalk:
    """`cut_nodes` have more links than shown. `node_limit_reached` means the walk stopped early."""

    nodes: tuple[GraphNode, ...]
    edges: tuple[GraphEdge, ...]
    cut_nodes: tuple[str, ...]
    node_limit_reached: bool


@dataclass(frozen=True)
class GraphPath:
    """`edges[i]` links `nodes[i]` to `nodes[i + 1]`. `backward` means it runs from end to start."""

    nodes: tuple[GraphNode, ...]
    edges: tuple[GraphEdge, ...]
    backward: bool


def neighbors_query(direction: Direction, edge_kinds: Sequence[str]) -> str:
    # Relationship types cannot be query parameters, so only known ones may reach the query text.
    if direction not in _ARROWS:
        raise ValueError(f"Direction must be one of {', '.join(_ARROWS)}")
    if not edge_kinds or not set(edge_kinds) <= set(EDGE_KINDS):
        raise ValueError(f"Edge types must be one or more of {', '.join(EDGE_KINDS)}")
    left, right = _ARROWS[direction]
    return f"""
    UNWIND $ids AS id
    MATCH (a:{_SYMBOLS} {{id: id}})
    WHERE a.repo_id = $repo_id
    CALL (a) {{
      MATCH (a){left}[r:{"|".join(edge_kinds)}]{right}(n:{_SYMBOLS}|ExternalModule)
      WHERE n.repo_id = $repo_id
      RETURN r, n
      ORDER BY CASE r.resolution WHEN 'exact' THEN 0 ELSE 1 END, r.line, n.id
      LIMIT $fan_out
    }}
    RETURN a.id AS source_id, startNode(r).id AS from_id, endNode(r).id AS to_id,
           type(r) AS edge_kind, r.via AS via, r.line AS line, r.resolution AS resolution,
           {_node_fields("n")}
    """


async def explore(
    driver: AsyncDriver | None,
    database: str,
    repo: PinnedRepo,
    names: Sequence[str],
    *,
    direction: Direction = "out",
    hops: int = 1,
    edge_kinds: Sequence[str] = DEFAULT_EDGES,
    fan_out: int = MAX_FAN_OUT,
    max_nodes: int = MAX_NODES,
) -> GraphWalk:
    """Walk breadth-first from symbols named `path::Symbol`, or a path for a file.

    A class also starts from its methods, since most links belong to them.
    """
    if not 1 <= hops <= MAX_HOPS:
        raise ValueError(f"Hops must be between 1 and {MAX_HOPS}")
    query = neighbors_query(direction, edge_kinds)
    starts, methods = await _start_nodes(driver, database, repo, names)
    nodes: dict[str, GraphNode] = {row["id"]: _node(row, 0) for row in starts}
    edges: dict[GraphEdge, None] = {}
    cut: dict[str, None] = {}
    limit_reached = len(nodes) + len(methods) > max_nodes
    for row in methods[: max(max_nodes - len(nodes), 0)]:
        nodes.setdefault(row["id"], _node(row, 0))
        owner = nodes[row["class_id"]].name
        edges[
            GraphEdge(owner, row["name"], "DEFINES", None, row["line"], row["resolution"])
        ] = None

    frontier = list(nodes)
    for depth in range(1, hops + 1):
        if not frontier:
            break
        params = {"ids": frontier, "repo_id": repo.graph_id, "fan_out": fan_out + 1}
        rows = await read_rows(driver, database, query, params)
        # Neo4j may return the sources in any order, and the order decides what the limits drop.
        position = {node_id: index for index, node_id in enumerate(frontier)}
        rows.sort(
            key=lambda row: (
                position[row["source_id"]],
                row["resolution"] != "exact",
                row["line"] is None,
                row["line"] or 0,
                row["id"],
                row["edge_kind"],
            )
        )
        kept: list[dict[str, Any]] = []
        used: dict[str, int] = {}
        for row in rows:
            source = row["source_id"]
            used[source] = used.get(source, 0) + 1
            if used[source] > fan_out:
                cut[nodes[source].name] = None
            else:
                kept.append(row)
        # Exact links of the whole level come first, so guesses are what the node limit drops.
        kept.sort(key=lambda row: row["resolution"] != "exact")
        frontier = []
        for row in kept:
            if row["id"] not in nodes:
                if len(nodes) >= max_nodes:
                    limit_reached = True
                    continue
                nodes[row["id"]] = _node(row, depth)
                if row["kind"] != "ExternalModule":
                    frontier.append(row["id"])
            edge = GraphEdge(
                nodes[row["from_id"]].name,
                nodes[row["to_id"]].name,
                row["edge_kind"],
                row["via"],
                row["line"],
                row["resolution"],
            )
            edges[edge] = None
    return GraphWalk(tuple(nodes.values()), tuple(edges), tuple(cut), limit_reached)


async def find_path(
    driver: AsyncDriver | None,
    database: str,
    repo: PinnedRepo,
    start: str,
    end: str,
) -> GraphPath | None:
    """Return a shortest path from start to end, or from end to start if only that exists."""
    if start == end:
        raise ValueError("A path needs two different symbols")
    from_ids, to_ids = await asyncio.gather(
        _path_ids(driver, database, repo, start), _path_ids(driver, database, repo, end)
    )
    for backward in (False, True):
        ends = (to_ids, from_ids) if backward else (from_ids, to_ids)
        params = {"from_ids": ends[0], "to_ids": ends[1], "repo_id": repo.graph_id}
        rows = await read_rows(driver, database, SHORTEST_PATH, params)
        if rows:
            nodes = tuple(_node(row, depth) for depth, row in enumerate(rows))
            edges = tuple(
                GraphEdge(
                    before["name"],
                    row["name"],
                    row["edge_kind"],
                    row["via"],
                    row["line"],
                    row["resolution"],
                )
                for before, row in zip(rows, rows[1:], strict=False)
            )
            return GraphPath(nodes, edges, backward)
    return None


async def _path_ids(
    driver: AsyncDriver | None, database: str, repo: PinnedRepo, name: str
) -> list[str]:
    starts, methods = await _start_nodes(driver, database, repo, [name])
    return [row["id"] for row in (*starts, *methods)]


async def _start_nodes(
    driver: AsyncDriver | None, database: str, repo: PinnedRepo, names: Iterable[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return the named nodes, and the methods of those that are classes."""
    ids = {symbol_node_id(repo.graph_id, name): name for name in names}
    if not ids:
        raise ValueError("At least one symbol is required")
    params = {"ids": list(ids), "repo_id": repo.graph_id}
    found = {row["id"]: row for row in await read_rows(driver, database, START_NODES, params)}
    missing = [name for node_id, name in ids.items() if node_id not in found]
    if missing:
        raise SymbolNotFound(f"No symbol named {', '.join(missing)}; use the full path::Symbol")
    starts = [found[node_id] for node_id in ids]
    classes = [row["id"] for row in starts if row["kind"] == "Class"]
    if not classes:
        return starts, []
    params = {"ids": classes, "repo_id": repo.graph_id, "limit": MAX_CLASS_METHODS}
    methods = await read_rows(driver, database, CLASS_METHODS, params)
    return starts, [row for row in methods if row["id"] not in found]


def _node(row: dict[str, Any], depth: int) -> GraphNode:
    return GraphNode(
        name=row["name"],
        kind=row["kind"],
        path=row["path"],
        start_line=row["start_line"],
        end_line=row["end_line"],
        depth=depth,
        unresolved_calls=tuple(row["unresolved_calls"] or ()),
    )
