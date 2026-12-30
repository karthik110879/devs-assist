from typing import Any

from neo4j import AsyncDriver

from app.engine.graph.schema import repo_node_id, require_driver

LOOKUP_CYPHER = """
MATCH (n {repo_id: $repo_id})
RETURN n.id AS id, labels(n) AS labels, n.repo_id AS repo_id
ORDER BY labels, id
"""

COUNT_CYPHER = """
MATCH (n {repo_id: $repo_id})
RETURN count(n) AS count
"""

REPO_INDEX_CYPHER = """
MATCH (r:Repo {id: $id})
RETURN r.commit_sha AS commit_sha,
       r.index_version AS index_version,
       r.embedding_model AS embedding_model
"""

DELETE_CYPHER = """
MATCH (n {repo_id: $repo_id})
CALL (n) {
  DETACH DELETE n
} IN TRANSACTIONS OF 500 ROWS
"""


async def list_repo_nodes(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
) -> list[dict[str, Any]]:
    driver = require_driver(driver)
    async with driver.session(database=database) as session:
        result = await session.run(LOOKUP_CYPHER, repo_id=repo_id)
        return [dict(record) async for record in result]


async def count_repo_nodes(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
) -> int:
    driver = require_driver(driver)
    async with driver.session(database=database) as session:
        result = await session.run(COUNT_CYPHER, repo_id=repo_id)
        record = await result.single()
    if record is None:
        return 0
    return int(record["count"])


async def get_repo_index(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
) -> dict[str, Any] | None:
    """Return the commit, index version, and embedding model stamped on the Repo node."""
    driver = require_driver(driver)
    async with driver.session(database=database) as session:
        result = await session.run(REPO_INDEX_CYPHER, id=repo_node_id(repo_id))
        record = await result.single()
    return None if record is None else dict(record)


async def delete_repo_graph(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
) -> None:
    driver = require_driver(driver)
    async with driver.session(database=database) as session:
        result = await session.run(DELETE_CYPHER, repo_id=repo_id)
        await result.consume()
