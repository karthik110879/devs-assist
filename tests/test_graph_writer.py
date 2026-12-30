import asyncio
from pathlib import Path
from uuid import UUID

import pytest
from fake_neo4j import FakeNeo4jDriver

from app.engine.chunk.chunker import chunk_repo
from app.engine.chunk.model import ChunkResult
from app.engine.graph.errors import Neo4jUnavailable
from app.engine.graph.nodes import count_repo_nodes, list_repo_nodes
from app.engine.graph.schema import INDEX_VERSION, repo_node_id
from app.engine.graph.writer import write_repo_graph
from app.engine.parse.model import ParseResult
from app.engine.parse.parser import parse_file
from app.engine.resolve.model import ResolveResult
from app.engine.resolve.resolver import resolve_repo

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "resolve"
REPO_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
REPO_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")


def _parsed(repo_id: UUID) -> ParseResult:
    return ParseResult(
        files=[
            parse_file(
                str(repo_id), name, (FIXTURE / name).read_text(encoding="utf-8"), "python"
            )
            for name in ("app.py", "util.py")
        ]
    )


def _graph(repo_id: UUID) -> tuple[ResolveResult, ChunkResult, dict[str, str | None]]:
    parsed = _parsed(repo_id)
    return (
        resolve_repo(parsed),
        chunk_repo(parsed, 800),
        {item.path: item.language for item in parsed.files},
    )


def _repo(repo_id: UUID, name: str) -> dict[str, object]:
    return {
        "repo_id": repo_id,
        "name": name,
        "git_url": f"https://github.com/org/{name}.git",
        "branch": "main",
        "commit_sha": "abc123",
    }


def _write(driver: FakeNeo4jDriver, repo_id: UUID, name: str) -> dict[str, int]:
    resolved, chunked, languages = _graph(repo_id)
    return asyncio.run(
        write_repo_graph(driver, "neo4j", _repo(repo_id, name), resolved, chunked, languages)
    )


def test_write_keeps_repos_isolated() -> None:
    driver = FakeNeo4jDriver()
    _write(driver, REPO_A, "backend")
    _write(driver, REPO_B, "frontend")

    nodes_a = asyncio.run(list_repo_nodes(driver, "neo4j", str(REPO_A)))
    nodes_b = asyncio.run(list_repo_nodes(driver, "neo4j", str(REPO_B)))
    assert nodes_a
    assert {node["repo_id"] for node in nodes_a} == {str(REPO_A)}
    assert {node["repo_id"] for node in nodes_b} == {str(REPO_B)}
    assert asyncio.run(count_repo_nodes(driver, "neo4j", str(REPO_A))) == len(nodes_a)
    assert {node["id"] for node in nodes_b}.isdisjoint({node["id"] for node in nodes_a})


def test_rewrite_does_not_duplicate_nodes() -> None:
    driver = FakeNeo4jDriver()
    first = _write(driver, REPO_A, "backend")
    count = asyncio.run(count_repo_nodes(driver, "neo4j", str(REPO_A)))
    second = _write(driver, REPO_A, "backend")

    assert first["nodes_written"] == count
    assert second["nodes_written"] == count
    assert asyncio.run(count_repo_nodes(driver, "neo4j", str(REPO_A))) == count
    assert len(driver.nodes) == count


def test_chunk_links_to_file_and_symbol() -> None:
    driver = FakeNeo4jDriver()
    resolved, chunked, _ = _graph(REPO_A)
    _write(driver, REPO_A, "backend")

    chunk = next(item for item in chunked.chunks if item.kind == "function")
    contains = [
        rel
        for rel in driver.relationships
        if rel["kind"] == "CONTAINS" and rel["to_id"] == chunk.id
    ]
    chunk_of = [
        rel
        for rel in driver.relationships
        if rel["kind"] == "CHUNK_OF" and rel["from_id"] == chunk.id
    ]
    assert contains and contains[0]["from_id"] == chunk.file_id
    assert chunk_of and chunk_of[0]["to_id"] == chunk.symbol_id
    assert any(symbol.id == chunk.symbol_id for symbol in resolved.symbols)


def test_file_and_symbol_nodes_omit_source_text() -> None:
    driver = FakeNeo4jDriver()
    _write(driver, REPO_A, "backend")

    for node in driver.nodes:
        if "CodeChunk" in node["labels"]:
            assert node.get("text")
            continue
        assert "source" not in node
        assert "text" not in node
        if "File" in node["labels"]:
            assert node["language"] == "python"
            assert node["path"]
            assert "name" in node
        if "Repo" in node["labels"]:
            assert node["id"] == repo_node_id(str(REPO_A))
            assert node["git_url"]
            assert node["index_version"] == INDEX_VERSION


def test_search_properties_hold_split_names_and_leave_chunk_text_unchanged() -> None:
    source = (
        "class UserPage:\n"
        "    def loadUserProfile(self):\n"
        "        return fetch_user(self.id)\n"
    )
    parsed = ParseResult(files=[parse_file(str(REPO_A), "app/user_page.py", source, "python")])
    chunked = chunk_repo(parsed, 800)
    driver = FakeNeo4jDriver()
    asyncio.run(
        write_repo_graph(
            driver, "neo4j", _repo(REPO_A, "web"), resolve_repo(parsed), chunked, {}
        )
    )

    names = {node["name"]: node["search_name"] for node in driver.nodes if "search_name" in node}
    assert names == {
        "user_page.py": "app user_page user page py",
        "UserPage": "UserPage User Page",
        "loadUserProfile": "UserPage User Page loadUserProfile load User Profile",
    }
    chunk = next(node for node in driver.nodes if node.get("kind") == "function")
    assert chunk["search_text"].startswith(
        "app user_page user page py UserPage User Page loadUserProfile load User Profile "
    )
    assert "fetch_user fetch user" in chunk["search_text"]
    assert chunk["text"] == next(item.text for item in chunked.chunks if item.id == chunk["id"])


def test_references_keep_each_via_and_types_keep_their_declaration() -> None:
    source = (
        "import { x } from './x';\n"
        "export interface Props { a: string }\n"
        "const Row = () => null;\n"
        "export const Page = () => <Row a={Row} />;\n"
    )
    parsed = ParseResult(files=[parse_file(str(REPO_A), "page.tsx", source, "tsx")])
    resolved = resolve_repo(parsed)
    page = f"{REPO_A}:page.tsx::Page"
    resolved.unresolved_names[page] = ["load"]
    driver = FakeNeo4jDriver()
    asyncio.run(
        write_repo_graph(
            driver, "neo4j", _repo(REPO_A, "web"), resolved, chunk_repo(parsed, 800), {}
        )
    )

    links = [rel for rel in driver.relationships if rel["kind"] == "REFERENCES"]
    # Both links share their ends and their line.
    assert {(rel["from_id"], rel["via"], rel["resolution"]) for rel in links} == {
        (page, "jsx", "exact"),
        (page, "prop", "exact"),
    }
    nodes = {node["id"]: node for node in driver.nodes}
    assert nodes[f"{REPO_A}:page.tsx::Props"]["declaration"] == "interface"
    assert nodes[page]["unresolved_calls"] == ["load"]
    assert "unresolved_calls" not in nodes[f"{REPO_A}:page.tsx::Row"]


def test_missing_driver_raises() -> None:
    resolved, chunked, languages = _graph(REPO_A)
    with pytest.raises(Neo4jUnavailable, match="Neo4j is not configured"):
        asyncio.run(
            write_repo_graph(None, "neo4j", _repo(REPO_A, "backend"), resolved, chunked, languages)
        )
