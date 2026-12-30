from typing import Any

from neo4j import AsyncDriver

from app.engine.graph.schema import require_driver
from app.engine.graph.writer import WRITE_BATCH, node_query

EMBEDDING_QUERY = node_query("CodeChunk")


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
