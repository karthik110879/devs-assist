import asyncio
from pathlib import Path
from uuid import UUID

import pytest
from fake_embed import FakeEmbedder
from fake_neo4j import FakeNeo4jDriver
from fake_postgres import FakePostgresPool

from app.engine.chunk.chunker import chunk_repo
from app.engine.chunk.model import ChunkResult
from app.engine.embed.errors import EmbeddingModelError
from app.engine.embed.stage import run_embed_stage
from app.engine.graph.nodes import get_repo_index
from app.engine.graph.schema import INDEX_VERSION
from app.engine.graph.writer import write_repo_graph
from app.engine.parse.model import ParseResult
from app.engine.parse.parser import parse_file
from app.engine.resolve.resolver import resolve_repo
from app.engine.retrieval.index import search_chunks_by_vector
from app.engine.store.postgres import (
    create_ingest_job,
    get_job,
    get_repo,
    update_job_repo_stage,
    update_repo_status,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "resolve"


def _create_job(pool: FakePostgresPool, *names: str) -> tuple[UUID, dict[str, UUID]]:
    job_id = asyncio.run(
        create_ingest_job(
            pool,
            [{"git_url": f"https://github.com/org/{name}.git", "name": name} for name in names],
        )
    )
    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    return job_id, {repo["name"]: repo["repo_id"] for repo in job["repos"]}


def _parsed(repo_id: UUID) -> ParseResult:
    return ParseResult(
        files=[
            parse_file(
                str(repo_id), name, (FIXTURE / name).read_text(encoding="utf-8"), "python"
            )
            for name in ("app.py", "util.py")
        ]
    )


def _job_repos(pool: FakePostgresPool, job_id: UUID) -> dict[str, dict]:
    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    return {repo["name"]: repo for repo in job["repos"]}


def _prepare_graph(
    pool: FakePostgresPool,
    job_id: UUID,
    repo_id: UUID,
    driver: FakeNeo4jDriver,
) -> ChunkResult:
    parsed = _parsed(repo_id)
    resolved = resolve_repo(parsed)
    chunked = chunk_repo(parsed, 800)
    stored = asyncio.run(get_repo(pool, repo_id))
    assert stored is not None
    languages = {item.path: item.language for item in parsed.files}
    asyncio.run(write_repo_graph(driver, "neo4j", stored, resolved, chunked, languages))
    asyncio.run(
        update_job_repo_stage(pool, job_id, repo_id, "writing_graph", counts={"chunks": 1})
    )
    asyncio.run(update_repo_status(pool, repo_id, "writing_graph"))
    return chunked


def test_embed_stage_sets_ready_and_stores_vectors() -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend")
    repo_id = ids["backend"]
    driver = FakeNeo4jDriver()
    chunked = _prepare_graph(pool, job_id, repo_id, driver)
    embedder = FakeEmbedder()

    asyncio.run(
        run_embed_stage(
            pool,
            job_id,
            {repo_id: chunked},
            driver=driver,
            database="neo4j",
            model_name="fake",
            dimensions=384,
            embedder=embedder,
        )
    )

    row = _job_repos(pool, job_id)["backend"]
    repo = asyncio.run(get_repo(pool, repo_id))
    chunks = [node for node in driver.nodes if "CodeChunk" in node["labels"]]
    assert repo is not None
    assert repo["status"] == "ready"
    assert repo["last_ingested_at"] is not None
    assert row["stage"] == "ready"
    assert row["counts"]["embeddings_written"] == len(chunked.chunks)
    assert chunks
    assert all(len(node["embedding"]) == 384 for node in chunks)
    index = asyncio.run(get_repo_index(driver, "neo4j", str(repo_id)))
    assert index is not None
    assert index["embedding_model"] == "fake"
    assert index["index_version"] == INDEX_VERSION


def test_embedding_model_write_failure_prevents_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(*_args: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("app.engine.embed.stage.write_embedding_model", _boom)
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend")
    repo_id = ids["backend"]
    driver = FakeNeo4jDriver()
    chunked = _prepare_graph(pool, job_id, repo_id, driver)

    asyncio.run(
        run_embed_stage(
            pool,
            job_id,
            {repo_id: chunked},
            driver=driver,
            database="neo4j",
            model_name="fake",
            dimensions=384,
            embedder=FakeEmbedder(),
        )
    )

    row = _job_repos(pool, job_id)["backend"]
    assert row["stage"] == "failed"
    assert row["job_repo_error"] == "Embedding failed"


def test_vector_query_returns_only_one_repo() -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend", "frontend")
    driver = FakeNeo4jDriver()
    chunked = {
        repo_id: _prepare_graph(pool, job_id, repo_id, driver) for repo_id in ids.values()
    }
    embedder = FakeEmbedder()
    asyncio.run(
        run_embed_stage(
            pool,
            job_id,
            chunked,
            driver=driver,
            database="neo4j",
            model_name="fake",
            dimensions=384,
            embedder=embedder,
        )
    )

    query = embedder.embed_texts([chunked[ids["backend"]].chunks[0].text])[0]
    hits = asyncio.run(
        search_chunks_by_vector(driver, "neo4j", str(ids["backend"]), query, limit=10)
    )
    assert hits
    assert {hit["repo_id"] for hit in hits} == {str(ids["backend"])}


def test_missing_driver_fails_repo_and_leaves_the_other() -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend", "frontend")
    backend = ids["backend"]
    frontend = ids["frontend"]
    driver = FakeNeo4jDriver()
    chunked = _prepare_graph(pool, job_id, backend, driver)
    asyncio.run(update_job_repo_stage(pool, job_id, frontend, "writing_graph"))
    asyncio.run(update_repo_status(pool, frontend, "writing_graph"))

    asyncio.run(
        run_embed_stage(
            pool,
            job_id,
            {backend: chunked},
            driver=None,
            database="neo4j",
            model_name="fake",
            dimensions=384,
            embedder=FakeEmbedder(),
        )
    )

    rows = _job_repos(pool, job_id)
    assert rows["backend"]["stage"] == "failed"
    assert rows["backend"]["job_repo_error"] == "Neo4j is not configured"
    assert rows["frontend"]["stage"] == "writing_graph"


def test_model_failure_and_dimension_mismatch_fail_that_repo() -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend", "frontend")
    driver = FakeNeo4jDriver()
    chunked = {
        repo_id: _prepare_graph(pool, job_id, repo_id, driver) for repo_id in ids.values()
    }

    class _FailBackend(FakeEmbedder):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            self.calls += 1
            if self.calls == 1:
                raise EmbeddingModelError("Embedding model failed")
            return super().embed_texts(texts)

    asyncio.run(
        run_embed_stage(
            pool,
            job_id,
            chunked,
            driver=driver,
            database="neo4j",
            model_name="fake",
            dimensions=384,
            embedder=_FailBackend(),
        )
    )
    rows = _job_repos(pool, job_id)
    assert rows["backend"]["stage"] == "failed"
    assert rows["backend"]["job_repo_error"] == "Embedding model failed"
    assert rows["frontend"]["stage"] == "ready"

    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend")
    driver = FakeNeo4jDriver()
    chunked_one = {ids["backend"]: _prepare_graph(pool, job_id, ids["backend"], driver)}
    asyncio.run(
        run_embed_stage(
            pool,
            job_id,
            chunked_one,
            driver=driver,
            database="neo4j",
            model_name="fake",
            dimensions=384,
            embedder=FakeEmbedder(dimensions=8),
        )
    )
    row = _job_repos(pool, job_id)["backend"]
    assert row["stage"] == "failed"
    assert row["job_repo_error"] == "Embedding dimensions do not match"
