from typing import Any

from neo4j import AsyncDriver

from app.engine.chunk.model import ChunkResult
from app.engine.graph.nodes import delete_repo_graph
from app.engine.graph.schema import (
    GRAPH_LABELS,
    INDEX_VERSION,
    SYMBOL_LABELS,
    repo_node_id,
    require_driver,
)
from app.engine.graph.terms import expand_text
from app.engine.resolve.model import ResolveResult

WRITE_BATCH = 500
EDGE_KINDS = ("DEFINES", "IMPORTS", "INHERITS", "CALLS", "REFERENCES")
# Ids are indexed per label, so a match without labels scans every node.
ANY_LABEL = "|".join(GRAPH_LABELS)


def node_query(label: str) -> str:
    return f"""
    UNWIND $rows AS row
    MERGE (n:{label} {{id: row.id}})
    SET n += row
    """


def edge_query(kind: str) -> str:
    if kind == "REFERENCES":
        merge = "MERGE (a)-[r:REFERENCES {line: row.line, via: row.via}]->(b)"
        setters = "SET r.repo_id = row.repo_id, r.resolution = row.resolution"
    elif kind in EDGE_KINDS:
        merge = f"MERGE (a)-[r:{kind} {{line: row.line}}]->(b)"
        setters = "SET r.repo_id = row.repo_id, r.resolution = row.resolution"
    else:
        merge = f"MERGE (a)-[r:{kind}]->(b)"
        setters = "SET r.repo_id = row.repo_id"
    return f"""
    UNWIND $rows AS row
    MATCH (a:{ANY_LABEL} {{id: row.from_id}})
    MATCH (b:{ANY_LABEL} {{id: row.to_id}})
    {merge}
    {setters}
    """


async def write_repo_graph(
    driver: AsyncDriver | None,
    database: str,
    repo: dict[str, Any],
    resolved: ResolveResult,
    chunked: ChunkResult,
    languages: dict[str, str | None],
) -> dict[str, int]:
    driver = require_driver(driver)
    repo_id = str(repo["repo_id"])
    nodes = _node_rows(repo_id, repo, resolved, chunked, languages)
    edges = _edge_rows(repo_id, resolved, chunked)

    await delete_repo_graph(driver, database, repo_id)
    async with driver.session(database=database) as session:
        for label, rows in nodes.items():
            await _write_batches(session, node_query(label), rows)
        for kind, rows in edges.items():
            await _write_batches(session, edge_query(kind), rows)

    return {
        "nodes_written": sum(len(rows) for rows in nodes.values()),
        "relationships_written": sum(len(rows) for rows in edges.values()),
    }


async def _write_batches(session: Any, query: str, rows: list[dict[str, Any]]) -> None:
    for start in range(0, len(rows), WRITE_BATCH):
        result = await session.run(query, rows=rows[start : start + WRITE_BATCH])
        await result.consume()


def _node_rows(
    repo_id: str,
    repo: dict[str, Any],
    resolved: ResolveResult,
    chunked: ChunkResult,
    languages: dict[str, str | None],
) -> dict[str, list[dict[str, Any]]]:
    rows: dict[str, list[dict[str, Any]]] = {label: [] for label in SYMBOL_LABELS}
    rows["Repo"] = [
        {
            "id": repo_node_id(repo_id),
            "repo_id": repo_id,
            "name": repo.get("name"),
            "git_url": repo.get("git_url"),
            "branch": repo.get("branch"),
            "commit_sha": repo.get("commit_sha"),
            "index_version": INDEX_VERSION,
        }
    ]
    seen: set[str] = set()
    for symbol in resolved.symbols:
        if symbol.repo_id != repo_id or symbol.id in seen or symbol.kind not in SYMBOL_LABELS:
            continue
        seen.add(symbol.id)
        row: dict[str, Any] = {
            "id": symbol.id,
            "repo_id": repo_id,
            "name": symbol.name,
            "search_name": expand_text(_local_name(symbol.qualified_name)),
        }
        if symbol.kind == "File":
            row["path"] = symbol.file_path
            row["language"] = languages.get(symbol.file_path)
        else:
            row["qualified_name"] = symbol.qualified_name
            row["file_path"] = symbol.file_path
            row["start_line"] = symbol.start_line
            row["end_line"] = symbol.end_line
            row["signature"] = symbol.signature
            row["docstring"] = symbol.docstring
        if symbol.kind == "Class":
            row["declaration"] = symbol.declaration
        if symbol.id in resolved.unresolved_names:
            row["unresolved_calls"] = resolved.unresolved_names[symbol.id]
        rows[symbol.kind].append(row)

    rows["ExternalModule"] = []
    seen_modules: set[str] = set()
    for module in resolved.external_modules:
        if module.repo_id != repo_id or module.id in seen_modules:
            continue
        seen_modules.add(module.id)
        rows["ExternalModule"].append(
            {"id": module.id, "repo_id": repo_id, "name": module.name}
        )

    owners = {
        symbol.id: _local_name(symbol.qualified_name)
        for symbol in resolved.symbols
        if symbol.kind != "File"
    }
    rows["CodeChunk"] = [
        {
            "id": chunk.id,
            "repo_id": repo_id,
            "kind": chunk.kind,
            "file_path": chunk.file_path,
            "start_line": chunk.start_line,
            "end_line": chunk.end_line,
            "part": chunk.part,
            "text": chunk.text,
            "search_text": expand_text(
                f"{chunk.file_path} {owners.get(chunk.symbol_id, '')} {chunk.text}"
            ),
        }
        for chunk in chunked.chunks
        if chunk.repo_id == repo_id
    ]
    return rows


def _local_name(qualified_name: str) -> str:
    """Drop the file path from `path::Class.method`. A File's qualified name is its path."""
    return qualified_name.partition("::")[2] or qualified_name


def _edge_rows(
    repo_id: str,
    resolved: ResolveResult,
    chunked: ChunkResult,
) -> dict[str, list[dict[str, Any]]]:
    edges: dict[str, list[dict[str, Any]]] = {kind: [] for kind in EDGE_KINDS}
    edges["CONTAINS"] = []
    edges["CHUNK_OF"] = []
    repo_node = repo_node_id(repo_id)
    for symbol in resolved.symbols:
        if symbol.kind == "File" and symbol.repo_id == repo_id:
            edges["CONTAINS"].append(_link(repo_id, repo_node, symbol.id))

    seen: set[tuple[str, str, str, int, str | None]] = set()
    for edge in resolved.edges:
        if edge.repo_id != repo_id or edge.to_id is None or edge.kind not in EDGE_KINDS:
            continue
        key = (edge.kind, edge.from_id, edge.to_id, edge.line, edge.via)
        if key in seen:
            continue
        seen.add(key)
        row = {
            "repo_id": repo_id,
            "from_id": edge.from_id,
            "to_id": edge.to_id,
            "line": edge.line,
            "resolution": edge.resolution,
        }
        if edge.via is not None:
            row["via"] = edge.via
        edges[edge.kind].append(row)

    for chunk in chunked.chunks:
        if chunk.repo_id != repo_id:
            continue
        edges["CONTAINS"].append(_link(repo_id, chunk.file_id, chunk.id))
        edges["CHUNK_OF"].append(_link(repo_id, chunk.id, chunk.symbol_id))
    return edges


def _link(repo_id: str, from_id: str, to_id: str) -> dict[str, Any]:
    return {"repo_id": repo_id, "from_id": from_id, "to_id": to_id}
