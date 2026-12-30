from typing import Any

from neo4j import AsyncDriver

from app.engine.graph.schema import repo_node_id, require_driver
from app.engine.graph.writer import WRITE_BATCH, node_query

EMBEDDING_QUERY = node_query("CodeChunk")
REPO_QUERY = node_query("Repo")


async def write_chunk_embeddings(
    driver: AsyncDriver | None,
    database: str,
    rows: list[dict[str, Any]],
) -> int:
    driver = require_driver(driver)
    async with driver.session(database=database) as session:
        for start in range(0, len(rows), WRITE_BATCH):
            result = await session.run(
                EMBEDDING_QUERY, rows=rows[start : start + WRITE_BATCH]
            )
            await result.consume()
    return len(rows)


async def write_embedding_model(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
    model_name: str,
) -> None:
    driver = require_driver(driver)
    row = {"id": repo_node_id(repo_id), "repo_id": repo_id, "embedding_model": model_name}
    async with driver.session(database=database) as session:
        result = await session.run(REPO_QUERY, rows=[row])
        await result.consume()
