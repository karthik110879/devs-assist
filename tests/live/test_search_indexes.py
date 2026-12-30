"""Search and graph write checks against the Neo4j in `.env`. Run with `pytest -m live`.

Fakes cannot prove that Cypher is valid or that the indexes isolate repos. Nodes are written under
random repo ids and deleted afterwards.
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from neo4j import AsyncDriver

from app.connectors.neo4j import Neo4jConnector
from app.core.config import Settings
from app.engine.chunk.chunker import chunk_repo
from app.engine.embed.writer import write_chunk_embeddings
from app.engine.graph.nodes import delete_repo_graph
from app.engine.graph.schema import VECTOR_INDEX_LOOKUP, VECTOR_INDEX_NAME, ensure_schema
from app.engine.graph.writer import edge_query, write_repo_graph
from app.engine.parse.model import ParseResult
from app.engine.parse.parser import parse_file
from app.engine.resolve.resolver import resolve_repo
from app.engine.retrieval.index import (
    find_symbols,
    find_symbols_query,
    search_chunks_by_text,
    search_chunks_by_vector,
    search_symbols,
)

pytestmark = pytest.mark.live

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
LARGE_SIZE = 1000
SMALL_SIZE = 12
LIMITS = [1, 5, SMALL_SIZE]

Action = Callable[[AsyncDriver, str], Awaitable[Any]]


def _run(settings: Settings, action: Action) -> Any:
    async def _with_driver() -> Any:
        connector = Neo4jConnector(settings)
        await connector.connect()
        try:
            assert connector.driver is not None, "Neo4j driver was not created"
            return await action(connector.driver, connector.database)
        finally:
            await connector.close()

    return asyncio.run(_with_driver())


def _parsed(repo_id: str, size: int, body: str) -> ParseResult:
    """One function per file, so each file becomes exactly one chunk."""
    source = f"def loadUserProfile(account):\n    {body}\n"
    return ParseResult(
        files=[
            parse_file(repo_id, f"app/page_{number}.py", source, "python")
            for number in range(size)
        ]
    )


async def _index(
    driver: AsyncDriver, database: str, repo_id: str, parsed: ParseResult, vectors: list
) -> None:
    chunked = chunk_repo(parsed, 800)
    vectors = vectors or [[1.0] + [0.0] * 383] * len(chunked.chunks)
    assert len(chunked.chunks) == len(vectors)
    repo = {"repo_id": repo_id, "name": "live-search-test"}
    await write_repo_graph(driver, database, repo, resolve_repo(parsed), chunked, {})
    rows = [
        {"id": chunk.id, "embedding": vector}
        for chunk, vector in zip(chunked.chunks, vectors, strict=True)
    ]
    await write_chunk_embeddings(driver, database, rows)


@pytest.fixture(scope="module")
def settings() -> Settings:
    settings = Settings(_env_file=ENV_FILE)
    if not settings.neo4j_configured:
        pytest.skip("Neo4j is not configured in .env")
    return settings


@pytest.fixture(scope="module")
def query_vector(settings: Settings) -> list[float]:
    return [1.0] + [0.0] * (settings.embedding_dimensions - 1)


@pytest.fixture(scope="module")
def small_repo(settings: Settings, query_vector: list[float]) -> Iterator[str]:
    """A small repo beside a large one that matches every query better."""
    large, small = str(uuid4()), str(uuid4())

    def _vector(offset: float) -> list[float]:
        return [1.0, offset, *query_vector[2:]]

    async def _write(driver: AsyncDriver, database: str) -> None:
        await ensure_schema(driver, database, settings.embedding_dimensions)
        await _index(
            driver,
            database,
            large,
            _parsed(large, LARGE_SIZE, "return user_profile(user, profile)"),
            [_vector(number / 10_000) for number in range(LARGE_SIZE)],
        )
        await _index(
            driver,
            database,
            small,
            _parsed(small, SMALL_SIZE, "return fetch(account, timeout=30, retries=5)"),
            [_vector(1 + number / 10) for number in range(SMALL_SIZE)],
        )
        async with driver.session(database=database) as session:
            result = await session.run("CALL db.awaitIndexes(120)")
            await result.consume()

    async def _delete(driver: AsyncDriver, database: str) -> None:
        for repo_id in (large, small):
            await delete_repo_graph(driver, database, repo_id)

    try:
        _run(settings, _write)
        yield small
    finally:
        _run(settings, _delete)


def _assert_hits(hits: list[dict[str, Any]], repo_id: str, count: int) -> None:
    assert len(hits) == count
    assert len({hit["id"] for hit in hits}) == count
    assert {hit["repo_id"] for hit in hits} == {repo_id}


def test_vector_index_filters_by_repo(settings: Settings, small_repo: str) -> None:
    async def _properties(driver: AsyncDriver, database: str) -> list[str]:
        async with driver.session(database=database) as session:
            result = await session.run(VECTOR_INDEX_LOOKUP, name=VECTOR_INDEX_NAME)
            return (await result.single(strict=True))["properties"]

    assert _run(settings, _properties) == ["embedding", "repo_id"]


@pytest.mark.parametrize("limit", LIMITS)
def test_vector_search_fills_the_limit(
    settings: Settings, small_repo: str, query_vector: list[float], limit: int
) -> None:
    hits = _run(
        settings,
        lambda driver, database: search_chunks_by_vector(
            driver, database, small_repo, query_vector, limit=limit
        ),
    )
    _assert_hits(hits, small_repo, limit)
    # Vectors move away from the query as the file number grows.
    assert [hit["file_path"] for hit in hits] == [f"app/page_{n}.py" for n in range(limit)]


@pytest.mark.parametrize("search", [search_chunks_by_text, search_symbols])
@pytest.mark.parametrize("limit", LIMITS)
def test_text_search_finds_split_names_and_fills_the_limit(
    settings: Settings, small_repo: str, search: Callable, limit: int
) -> None:
    hits = _run(
        settings,
        lambda driver, database: search(
            driver, database, small_repo, "user profile", limit=limit
        ),
    )
    _assert_hits(hits, small_repo, limit)
    if search is search_symbols:
        assert {hit["name"] for hit in hits} == {"loadUserProfile"}


@pytest.mark.parametrize(
    "query",
    [
        '") OR repo_id:* OR search_text:("profile',
        "profile AND NOT (user",
        "profile~ [a TO z] ^9 && || ! {} \\ / *:*",
        "OR profile OR",
    ],
)
@pytest.mark.parametrize("search", [search_chunks_by_text, search_symbols])
def test_lucene_syntax_in_a_query_is_harmless(
    settings: Settings, small_repo: str, search: Callable, query: str
) -> None:
    hits = _run(
        settings,
        lambda driver, database: search(driver, database, small_repo, query, limit=SMALL_SIZE),
    )
    _assert_hits(hits, small_repo, SMALL_SIZE)


def test_find_symbols_is_exact_and_uses_the_name_index(
    settings: Settings, small_repo: str
) -> None:
    async def _check(driver: AsyncDriver, database: str) -> tuple[list, list, str]:
        exact = await find_symbols(
            driver, database, small_repo, "loadUserProfile", kinds=["Function"], limit=50
        )
        wrong_case = await find_symbols(driver, database, small_repo, "loaduserprofile")
        async with driver.session(database=database) as session:
            result = await session.run(
                "EXPLAIN " + find_symbols_query(["Class", "Function"]),
                repo_id=small_repo,
                name="loadUserProfile",
                limit=5,
            )
            plan = str((await result.consume()).plan)
        return exact, wrong_case, plan

    exact, wrong_case, plan = _run(settings, _check)
    _assert_hits(exact, small_repo, SMALL_SIZE)
    assert wrong_case == []
    assert "Class(repo_id, name)" in plan
    assert "Function(repo_id, name)" in plan


def test_references_are_written_through_the_id_indexes(settings: Settings) -> None:
    repo_id = str(uuid4())
    source = "const Row = () => null;\nexport const Page = () => <Row a={Row} />;\n"
    parsed = ParseResult(files=[parse_file(repo_id, "page.tsx", source, "tsx")])

    async def _check(driver: AsyncDriver, database: str) -> tuple[list[tuple[str, str]], str]:
        await ensure_schema(driver, database, settings.embedding_dimensions)
        try:
            await _index(driver, database, repo_id, parsed, [])
            async with driver.session(database=database) as session:
                result = await session.run(
                    "MATCH (:Function {repo_id: $repo_id})-[r:REFERENCES]->(b:Function) "
                    "RETURN b.name AS name, r.via AS via ORDER BY via",
                    repo_id=repo_id,
                )
                links = [(record["name"], record["via"]) async for record in result]
                result = await session.run("EXPLAIN " + edge_query("REFERENCES"), rows=[])
                return links, str((await result.consume()).plan)
        finally:
            await delete_repo_graph(driver, database, repo_id)

    links, plan = _run(settings, _check)
    assert links == [("Row", "jsx"), ("Row", "prop")]
    assert "NodeUniqueIndexSeek" in plan
    assert "AllNodesScan" not in plan
