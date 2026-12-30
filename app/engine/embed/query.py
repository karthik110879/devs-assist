from typing import Any

from neo4j import AsyncDriver

from app.engine.graph.schema import VECTOR_INDEX_NAME, require_driver

QUERY_CYPHER = """
CALL db.index.vector.queryNodes($index_name, $k, $embedding)
YIELD node, score
WHERE node.repo_id = $repo_id
RETURN node.id AS id, node.repo_id AS repo_id, score
"""


async def query_repo_chunks(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
    embedding: list[float],
    *,
    limit: int = 10,
) -> list[dict[str, Any]]:
    driver = require_driver(driver)
    overfetch = max(limit * 5, limit)
    async with driver.session(database=database) as session:
        result = await session.run(
            QUERY_CYPHER,
            index_name=VECTOR_INDEX_NAME,
            k=overfetch,
            embedding=embedding,
            repo_id=repo_id,
        )
        rows = [dict(record) async for record in result]
    return rows[:limit]
