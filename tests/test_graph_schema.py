import asyncio

import pytest
from fake_neo4j import FakeNeo4jDriver

from app.engine.graph.errors import Neo4jUnavailable
from app.engine.graph.schema import (
    DROP_VECTOR_INDEX,
    GRAPH_LABELS,
    SYMBOL_LABELS,
    VECTOR_INDEX_LOOKUP,
    chunk_node_id,
    ensure_schema,
    external_module_node_id,
    file_node_id,
    repo_node_id,
    require_driver,
    schema_statements,
    symbol_node_id,
)


def test_schema_cypher_creates_constraints_indexes_and_vector_index() -> None:
    sql = "\n".join(schema_statements(384))

    for label in GRAPH_LABELS:
        assert f"FOR (n:{label}) REQUIRE n.id IS UNIQUE" in sql
        assert f"FOR (n:{label}) ON (n.repo_id)" in sql
        assert "IF NOT EXISTS" in sql

    assert "CREATE VECTOR INDEX code_chunk_embedding IF NOT EXISTS" in sql
    assert "FOR (c:CodeChunk) ON (c.embedding) WITH [c.repo_id]" in sql
    assert "FOR (n:CodeChunk) ON EACH [n.search_text, n.repo_id]" in sql
    assert "FOR (n:File|Class|Function|Method) ON EACH [n.search_name, n.repo_id]" in sql
    for label in SYMBOL_LABELS:
        assert f"FOR (n:{label}) ON (n.repo_id, n.name)" in sql
    assert "`vector.dimensions`: 384" in sql
    assert "`vector.similarity_function`: 'cosine'" in sql


def test_ensure_schema_is_repeatable() -> None:
    driver = FakeNeo4jDriver()

    asyncio.run(ensure_schema(driver, "neo4j", 384))
    first_run = list(driver.statements)
    asyncio.run(ensure_schema(driver, "neo4j", 384))

    assert first_run == [VECTOR_INDEX_LOOKUP, *schema_statements(384)]
    assert driver.statements == first_run * 2


def test_ensure_schema_replaces_a_vector_index_without_the_repo_filter_once() -> None:
    driver = FakeNeo4jDriver()
    driver.vector_index_properties = ["embedding"]

    asyncio.run(ensure_schema(driver, "neo4j", 384))
    asyncio.run(ensure_schema(driver, "neo4j", 384))

    assert driver.statements.count(DROP_VECTOR_INDEX) == 1
    create = next(item for item in driver.statements if "CREATE VECTOR INDEX" in item)
    assert driver.statements.index(DROP_VECTOR_INDEX) < driver.statements.index(create)
    assert driver.vector_index_properties == ["embedding", "repo_id"]


def test_node_ids_include_repo_id_and_path_or_name() -> None:
    repo_id = "11111111-1111-1111-1111-111111111111"

    assert repo_node_id(repo_id) == repo_id
    assert file_node_id(repo_id, "app/main.py") == f"{repo_id}:app/main.py"
    assert symbol_node_id(repo_id, "app.main.create_app") == f"{repo_id}:app.main.create_app"
    assert (
        chunk_node_id(repo_id, "app/main.py::run", 10, 24, 0)
        == f"{repo_id}:app/main.py::run:10:24:0"
    )
    assert external_module_node_id(repo_id, "fastapi") == f"{repo_id}:fastapi"
    assert file_node_id(repo_id, "app/main.py") != "main.py"


def test_require_driver_raises_when_missing() -> None:
    with pytest.raises(Neo4jUnavailable, match="Neo4j is not configured"):
        require_driver(None)


def test_ensure_schema_requires_driver() -> None:
    with pytest.raises(Neo4jUnavailable, match="Neo4j is not configured"):
        asyncio.run(ensure_schema(None, "neo4j", 384))
