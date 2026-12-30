from typing import Any

from neo4j import AsyncDriver

from app.engine.graph.schema import require_driver

LOOKUP_CYPHER = """
MATCH (n {repo_id: $repo_id})
RETURN n.id AS id, labels(n) AS labels, n.repo_id AS repo_id
ORDER BY labels, id
"""

COUNT_CYPHER = """
MATCH (n {repo_id: $repo_id})
RETURN count(n) AS count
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


async def delete_repo_graph(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
) -> None:
    driver = require_driver(driver)
    async with driver.session(database=database) as session:
        result = await session.run(DELETE_CYPHER, repo_id=repo_id)
        await result.consume()
