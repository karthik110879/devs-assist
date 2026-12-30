import asyncio

import pytest
from fake_neo4j import FakeNeo4jDriver

from app.engine.graph.errors import Neo4jUnavailable
from app.engine.graph.nodes import count_repo_nodes, delete_repo_graph, list_repo_nodes
from app.engine.graph.schema import file_node_id, repo_node_id


def _seed_two_repos(driver: FakeNeo4jDriver) -> tuple[str, str]:
    repo_a = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    repo_b = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    driver.add_node(repo_id=repo_a, node_id=repo_node_id(repo_a), labels=["Repo"])
    driver.add_node(
        repo_id=repo_a,
        node_id=file_node_id(repo_a, "app/main.py"),
        labels=["File"],
    )
    driver.add_node(repo_id=repo_b, node_id=repo_node_id(repo_b), labels=["Repo"])
    driver.add_node(
        repo_id=repo_b,
        node_id=file_node_id(repo_b, "src/index.ts"),
        labels=["File"],
    )
    return repo_a, repo_b


def test_lookup_returns_only_one_repo() -> None:
    driver = FakeNeo4jDriver()
    repo_a, repo_b = _seed_two_repos(driver)

    nodes_a = asyncio.run(list_repo_nodes(driver, "neo4j", repo_a))
    count_a = asyncio.run(count_repo_nodes(driver, "neo4j", repo_a))
    nodes_b = asyncio.run(list_repo_nodes(driver, "neo4j", repo_b))

    assert count_a == 2
    assert {node["repo_id"] for node in nodes_a} == {repo_a}
    assert {node["id"] for node in nodes_a} == {
        repo_node_id(repo_a),
        file_node_id(repo_a, "app/main.py"),
    }
    assert {node["repo_id"] for node in nodes_b} == {repo_b}


def test_scoped_delete_removes_only_one_repo() -> None:
    driver = FakeNeo4jDriver()
    repo_a, repo_b = _seed_two_repos(driver)

    asyncio.run(delete_repo_graph(driver, "neo4j", repo_a))

    assert asyncio.run(count_repo_nodes(driver, "neo4j", repo_a)) == 0
    remaining = asyncio.run(list_repo_nodes(driver, "neo4j", repo_b))
    assert asyncio.run(count_repo_nodes(driver, "neo4j", repo_b)) == 2
    assert {node["repo_id"] for node in remaining} == {repo_b}


def test_graph_helpers_require_driver() -> None:
    with pytest.raises(Neo4jUnavailable, match="Neo4j is not configured"):
        asyncio.run(list_repo_nodes(None, "neo4j", "repo"))
    with pytest.raises(Neo4jUnavailable, match="Neo4j is not configured"):
        asyncio.run(delete_repo_graph(None, "neo4j", "repo"))
