"""Repo-scoped lookups over the Neo4j vector, full-text, and name indexes."""

from collections.abc import Sequence
from typing import Any

from neo4j import AsyncDriver, Query
from neo4j.exceptions import Neo4jError

from app.engine.graph.schema import (
    CHUNK_TEXT_INDEX_NAME,
    SYMBOL_LABELS,
    SYMBOL_NAME_INDEX_NAME,
    VECTOR_INDEX_NAME,
    require_driver,
)
from app.engine.graph.terms import lucene_terms
from app.engine.retrieval.errors import RetrievalTimeout

QUERY_TIMEOUT_SECONDS = 10.0
# Full-text search applies its limit before the filters, so a filtered search reads every match.
ALL_MATCHES = 1_000_000

CHUNK_FIELDS = """
c.id AS id, c.repo_id AS repo_id, c.file_path AS file_path, c.kind AS kind,
c.start_line AS start_line, c.end_line AS end_line, c.part AS part,
labels(o)[0] AS owner_kind, coalesce(o.qualified_name, o.path) AS owner_name,
o.start_line AS owner_start_line, o.end_line AS owner_end_line
"""
SYMBOL_FIELDS = """
n.id AS id, n.repo_id AS repo_id, labels(n)[0] AS kind, n.name AS name,
coalesce(n.qualified_name, n.path) AS qualified_name,
coalesce(n.file_path, n.path) AS file_path,
n.start_line AS start_line, n.end_line AS end_line
"""
CHUNK_OWNER = f"OPTIONAL MATCH (c)-[:CHUNK_OF]->(o:{'|'.join(SYMBOL_LABELS)})"
CHUNK_FILTER = """
($paths IS NULL OR c.file_path IN $paths) AND ($kinds IS NULL OR labels(o)[0] IN $kinds)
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
{CHUNK_OWNER}
RETURN {CHUNK_FIELDS}, score
ORDER BY score DESC, id
"""
EXACT_VECTOR_SEARCH = f"""
MATCH (c:CodeChunk {{repo_id: $repo_id}})
WHERE c.embedding IS NOT NULL
{CHUNK_OWNER}
WITH c, o
WHERE {CHUNK_FILTER}
WITH c, o, vector.similarity.cosine(c.embedding, $embedding) AS score
RETURN {CHUNK_FIELDS}, score
ORDER BY score DESC, id
LIMIT $limit
"""
# Cypher 25 deprecates this procedure, and its replacement needs Neo4j 2026.09.
CHUNK_TEXT_SEARCH = f"""
CYPHER 5
CALL db.index.fulltext.queryNodes('{CHUNK_TEXT_INDEX_NAME}', $lucene, {{limit: $index_limit}})
YIELD node AS c, score
WHERE c.repo_id = $repo_id
{CHUNK_OWNER}
WITH c, o, score
WHERE {CHUNK_FILTER}
RETURN {CHUNK_FIELDS}, score
ORDER BY score DESC, id
LIMIT $limit
"""
SYMBOL_TEXT_SEARCH = f"""
CYPHER 5
CALL db.index.fulltext.queryNodes('{SYMBOL_NAME_INDEX_NAME}', $lucene, {{limit: $index_limit}})
YIELD node AS n, score
WHERE n.repo_id = $repo_id
  AND ($paths IS NULL OR coalesce(n.file_path, n.path) IN $paths)
  AND ($kinds IS NULL OR labels(n)[0] IN $kinds)
RETURN {SYMBOL_FIELDS}, score
ORDER BY score DESC, id
LIMIT $limit
"""
FILE_SYMBOLS = f"""
MATCH (n:Class|Function|Method {{repo_id: $repo_id}})
WHERE n.file_path IN $paths
RETURN {SYMBOL_FIELDS}
ORDER BY file_path, start_line, id
"""


async def search_chunks_by_vector(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
    embedding: list[float],
    *,
    limit: int = 10,
    paths: Sequence[str] | None = None,
    kinds: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Find chunks by meaning. `kinds` filters on the symbol that owns the chunk."""
    params = {
        "repo_id": repo_id,
        "embedding": embedding,
        "limit": limit,
        "paths": paths,
        "kinds": kinds,
    }
    if paths is None and kinds is None:
        hits = await read_rows(driver, database, VECTOR_SEARCH, params)
        if len(hits) >= limit:
            return hits
    # Filtered index search is approximate and can miss chunks when the limit is close to the repo
    # size, and it cannot filter by path or kind. Scoring every chunk of one repo handles both.
    return await read_rows(driver, database, EXACT_VECTOR_SEARCH, params)


async def search_chunks_by_text(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
    query: str,
    *,
    limit: int = 10,
    paths: Sequence[str] | None = None,
    kinds: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    lucene = _lucene_query(repo_id, "search_text", query)
    if lucene is None:
        return []
    params = _text_params(repo_id, lucene, limit, paths, kinds)
    return await read_rows(driver, database, CHUNK_TEXT_SEARCH, params)


async def search_symbols(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
    query: str,
    *,
    limit: int = 10,
    paths: Sequence[str] | None = None,
    kinds: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    lucene = _lucene_query(repo_id, "search_name", query)
    if lucene is None:
        return []
    params = _text_params(repo_id, lucene, limit, paths, kinds)
    return await read_rows(driver, database, SYMBOL_TEXT_SEARCH, params)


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
    return await read_rows(driver, database, find_symbols_query(kinds), params)


async def symbols_in_files(
    driver: AsyncDriver | None,
    database: str,
    repo_id: str,
    paths: Sequence[str],
) -> list[dict[str, Any]]:
    if not paths:
        return []
    params = {"repo_id": repo_id, "paths": list(paths)}
    return await read_rows(driver, database, FILE_SYMBOLS, params)


async def read_rows(
    driver: AsyncDriver | None,
    database: str,
    query: str,
    params: dict[str, Any],
) -> list[dict[str, Any]]:
    """Run one read query. The server stops it after QUERY_TIMEOUT_SECONDS."""
    driver = require_driver(driver)
    try:
        async with driver.session(database=database) as session:
            result = await session.run(Query(query, timeout=QUERY_TIMEOUT_SECONDS), params)
            return [dict(record) async for record in result]
    except Neo4jError as exc:
        if "TransactionTimedOut" in (exc.code or ""):
            raise RetrievalTimeout("The graph lookup took too long; narrow the request") from exc
        raise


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


def _text_params(
    repo_id: str,
    lucene: str,
    limit: int,
    paths: Sequence[str] | None,
    kinds: Sequence[str] | None,
) -> dict[str, Any]:
    return {
        "repo_id": repo_id,
        "lucene": lucene,
        "limit": limit,
        "index_limit": limit if paths is None and kinds is None else ALL_MATCHES,
        "paths": paths,
        "kinds": kinds,
    }
