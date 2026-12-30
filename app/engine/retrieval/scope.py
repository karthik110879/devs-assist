from neo4j import AsyncDriver

from app.engine.graph.nodes import get_repo_index
from app.engine.graph.schema import INDEX_VERSION
from app.engine.retrieval.errors import StaleIndex


async def require_current_index(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
    embedding_model: str,
) -> None:
    """Raise StaleIndex unless the repo was indexed by this version with this embedding model."""
    index = await get_repo_index(driver, database, repo_id)
    if index is None:
        raise StaleIndex("Repository has no index; re-ingest the repository")
    if index["index_version"] != INDEX_VERSION:
        raise StaleIndex("Repository index is out of date; re-ingest the repository")
    if index["embedding_model"] != embedding_model:
        raise StaleIndex(
            "Repository was indexed with a different embedding model; re-ingest the repository"
        )
