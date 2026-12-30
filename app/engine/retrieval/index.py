"""Repo-scoped lookups over the Neo4j vector, full-text, and name indexes."""

from collections.abc import Sequence
from typing import Any

from neo4j import AsyncDriver

from app.engine.graph.schema import (
    CHUNK_TEXT_INDEX_NAME,
    SYMBOL_LABELS,
    SYMBOL_NAME_INDEX_NAME,
    VECTOR_INDEX_NAME,
    require_driver,
)
from app.engine.graph.terms import lucene_terms

CHUNK_FIELDS = """
c.id AS id, c.repo_id AS repo_id, c.file_path AS file_path, c.kind AS kind,
c.start_line AS start_line, c.end_line AS end_line, c.part AS part
"""
SYMBOL_FIELDS = """
n.id AS id, n.repo_id AS repo_id, labels(n)[0] AS kind, n.name AS name,
coalesce(n.qualified_name, n.path) AS qualified_name,
coalesce(n.file_path, n.path) AS file_path,
n.start_line AS start_line, n.end_line AS end_line
"""

VECTOR_SEARCH = f"""
CYPHER 25
MATCH (c:CodeChunk)
SEARCH c IN (
  VECTOR INDEX {VECTOR_INDEX_NAME}
  FOR $embedding
  WHERE c.repo_id = $repo_id
  LIMIT $limit
) SCORE AS score
RETURN {CHUNK_FIELDS}, score
ORDER BY score DESC, id
"""
EXACT_VECTOR_SEARCH = f"""
MATCH (c:CodeChunk {{repo_id: $repo_id}})
WHERE c.embedding IS NOT NULL
WITH c, vector.similarity.cosine(c.embedding, $embedding) AS score
RETURN {CHUNK_FIELDS}, score
ORDER BY score DESC, id
LIMIT $limit
"""
# Cypher 25 deprecates this procedure, and its replacement needs Neo4j 2026.09.
CHUNK_TEXT_SEARCH = f"""
CYPHER 5
CALL db.index.fulltext.queryNodes('{CHUNK_TEXT_INDEX_NAME}', $lucene, {{limit: $limit}})
YIELD node AS c, score
WHERE c.repo_id = $repo_id
RETURN {CHUNK_FIELDS}, score
ORDER BY score DESC, id
"""
SYMBOL_TEXT_SEARCH = f"""
CYPHER 5
CALL db.index.fulltext.queryNodes('{SYMBOL_NAME_INDEX_NAME}', $lucene, {{limit: $limit}})
YIELD node AS n, score
WHERE n.repo_id = $repo_id
RETURN {SYMBOL_FIELDS}, score
ORDER BY score DESC, id
"""


async def search_chunks_by_vector(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
    embedding: list[float],
    *,
    limit: int = 10,
) -> list[dict[str, Any]]:
    params = {"repo_id": repo_id, "embedding": embedding, "limit": limit}
    hits = await _read(driver, database, VECTOR_SEARCH, params)
    if len(hits) < limit:
        # Filtered index search is approximate and can miss chunks when the limit is close to
        # the repo size. The repo is small in that case, so scoring every chunk is cheap.
        hits = await _read(driver, database, EXACT_VECTOR_SEARCH, params)
    return hits


async def search_chunks_by_text(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
    query: str,
    *,
    limit: int = 10,
) -> list[dict[str, Any]]:
    lucene = _lucene_query(repo_id, "search_text", query)
    if lucene is None:
        return []
    params = {"repo_id": repo_id, "lucene": lucene, "limit": limit}
    return await _read(driver, database, CHUNK_TEXT_SEARCH, params)


async def search_symbols(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
    query: str,
    *,
    limit: int = 10,
) -> list[dict[str, Any]]:
    lucene = _lucene_query(repo_id, "search_name", query)
    if lucene is None:
        return []
    params = {"repo_id": repo_id, "lucene": lucene, "limit": limit}
    return await _read(driver, database, SYMBOL_TEXT_SEARCH, params)


async def find_symbols(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
    name: str,
    *,
    kinds: Sequence[str] = SYMBOL_LABELS,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Find symbols by exact, case-sensitive name. A File's name is its base name."""
    params = {"repo_id": repo_id, "name": name, "limit": limit}
    return await _read(driver, database, find_symbols_query(kinds), params)


def find_symbols_query(kinds: Sequence[str]) -> str:
    # Labels cannot be query parameters, so only known ones may reach the query text.
    if not kinds or not set(kinds) <= set(SYMBOL_LABELS):
        raise ValueError(f"Symbol kinds must be one or more of {', '.join(SYMBOL_LABELS)}")
    return f"""
    MATCH (n:{"|".join(kinds)} {{repo_id: $repo_id, name: $name}})
    RETURN {SYMBOL_FIELDS}
    ORDER BY file_path, start_line, id
    LIMIT $limit
    """


def _lucene_query(repo_id: str, field: str, query: str) -> str | None:
    """Require the repo inside the index, so other repos cannot use up the limit."""
    terms = lucene_terms(query)
    if not terms:
        return None
    return f'+repo_id:"{repo_id}" +{field}:({" ".join(terms)})'


async def _read(
    driver: AsyncDriver | None,
    database: str,
    query: str,
    params: dict[str, Any],
) -> list[dict[str, Any]]:
    driver = require_driver(driver)
    async with driver.session(database=database) as session:
        result = await session.run(query, params)
        return [dict(record) async for record in result]
