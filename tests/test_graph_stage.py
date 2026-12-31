import asyncio
import shutil
from pathlib import Path
from uuid import UUID

import pytest
from fake_embed import FakeEmbedder
from fake_neo4j import FakeNeo4jDriver
from fake_postgres import FakePostgresPool

from app.engine.chunk.chunker import chunk_repo
from app.engine.graph.nodes import list_repo_nodes
from app.engine.graph.stage import run_graph_stage
from app.engine.parse.model import ParseResult
from app.engine.parse.parser import parse_file
from app.engine.pipeline import run_ingest_pipeline
from app.engine.resolve.resolver import resolve_repo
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


def _parsed(repo_id: UUID, language: str = "python") -> ParseResult:
    return ParseResult(
        files=[
            parse_file(
                str(repo_id),
                name,
                (FIXTURE / name).read_text(encoding="utf-8"),
                language,
            )
            for name in ("app.py", "util.py")
        ]
    )


def _job_repos(pool: FakePostgresPool, job_id: UUID) -> dict[str, dict]:
    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    return {repo["name"]: repo for repo in job["repos"]}


def _prepare(
    pool: FakePostgresPool, job_id: UUID, repo_id: UUID
) -> tuple[ParseResult, dict]:
    parsed = _parsed(repo_id)
    resolved = {repo_id: resolve_repo(parsed)}
    chunked = {repo_id: chunk_repo(parsed, 800)}
    asyncio.run(update_job_repo_stage(pool, job_id, repo_id, "chunking", counts={"chunks": 1}))
    asyncio.run(update_repo_status(pool, repo_id, "chunking"))
    return parsed, {"parsed": {repo_id: parsed}, "resolved": resolved, "chunked": chunked}


def test_graph_stage_sets_writing_graph_and_counts() -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend")
    repo_id = ids["backend"]
    parsed, results = _prepare(pool, job_id, repo_id)
    driver = FakeNeo4jDriver()

    asyncio.run(
        run_graph_stage(
            pool,
            job_id,
            results["parsed"],
            results["resolved"],
            results["chunked"],
            driver=driver,
            database="neo4j",
        )
    )

    row = _job_repos(pool, job_id)["backend"]
    repo = asyncio.run(get_repo(pool, repo_id))
    assert repo is not None
    assert repo["status"] == "writing_graph"
    assert row["stage"] == "writing_graph"
    assert row["counts"]["chunks"] == 1
    assert row["counts"]["nodes_written"] >= 1
    assert row["counts"]["relationships_written"] >= 1
    file_node = next(node for node in driver.nodes if "File" in node["labels"])
    assert file_node["language"] == "python"
    assert parsed.files[0].language == "python"


def test_graph_stage_stores_parse_language() -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend")
    repo_id = ids["backend"]
    parsed = _parsed(repo_id, language="ruby")
    asyncio.run(update_job_repo_stage(pool, job_id, repo_id, "chunking"))
    asyncio.run(update_repo_status(pool, repo_id, "chunking"))
    driver = FakeNeo4jDriver()

    asyncio.run(
        run_graph_stage(
            pool,
            job_id,
            {repo_id: parsed},
            {repo_id: resolve_repo(parsed)},
            {repo_id: chunk_repo(parsed, 800)},
            driver=driver,
            database="neo4j",
        )
    )

    files = [node for node in driver.nodes if "File" in node["labels"]]
    assert files
    assert {node["language"] for node in files} == {"ruby"}


def test_missing_driver_fails_repo_and_leaves_the_other() -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend", "frontend")
    backend = ids["backend"]
    frontend = ids["frontend"]
    parsed_backend = _parsed(backend)
    parsed_frontend = _parsed(frontend)
    for repo_id in ids.values():
        asyncio.run(update_job_repo_stage(pool, job_id, repo_id, "chunking"))
        asyncio.run(update_repo_status(pool, repo_id, "chunking"))

    asyncio.run(
        run_graph_stage(
            pool,
            job_id,
            {backend: parsed_backend, frontend: parsed_frontend},
            {backend: resolve_repo(parsed_backend)},
            {backend: chunk_repo(parsed_backend, 800)},
            driver=None,
            database="neo4j",
        )
    )

    rows = _job_repos(pool, job_id)
    assert rows["backend"]["stage"] == "failed"
    assert rows["backend"]["job_repo_error"] == "Neo4j is not configured"
    assert rows["frontend"]["stage"] == "chunking"
    frontend_repo = asyncio.run(get_repo(pool, frontend))
    assert frontend_repo is not None
    assert frontend_repo["status"] == "chunking"


def test_graph_stage_isolates_write_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend", "frontend")
    parsed = {repo_id: _parsed(repo_id) for repo_id in ids.values()}
    resolved = {repo_id: resolve_repo(item) for repo_id, item in parsed.items()}
    chunked = {repo_id: chunk_repo(item, 800) for repo_id, item in parsed.items()}
    for repo_id in ids.values():
        asyncio.run(update_job_repo_stage(pool, job_id, repo_id, "chunking"))
        asyncio.run(update_repo_status(pool, repo_id, "chunking"))

    async def _fail_backend(driver, database, repo, resolved_result, chunked_result, languages):
        if str(repo["repo_id"]) == str(ids["backend"]):
            raise RuntimeError("boom")
        from app.engine.graph.writer import write_repo_graph

        return await write_repo_graph(
            driver, database, repo, resolved_result, chunked_result, languages
        )

    monkeypatch.setattr("app.engine.graph.stage.write_repo_graph", _fail_backend)
    driver = FakeNeo4jDriver()
    asyncio.run(
        run_graph_stage(
            pool,
            job_id,
            parsed,
            resolved,
            chunked,
            driver=driver,
            database="neo4j",
        )
    )

    rows = _job_repos(pool, job_id)
    assert rows["backend"]["stage"] == "failed"
    assert rows["backend"]["job_repo_error"] == "Graph write failed"
    assert rows["frontend"]["stage"] == "writing_graph"
    frontend_nodes = asyncio.run(list_repo_nodes(driver, "neo4j", str(ids["frontend"])))
    assert frontend_nodes


def test_pipeline_marks_repo_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend")
    driver = FakeNeo4jDriver()

    def _clone(_git_url: str, dest: Path, *_args: object, **_kwargs: object) -> str:
        shutil.copytree(FIXTURE, dest, dirs_exist_ok=True)
        return "abc123"

    monkeypatch.setattr("app.engine.git.stage.clone_repo", _clone)
    asyncio.run(
        run_ingest_pipeline(
            pool,
            job_id,
            workspace_dir=str(tmp_path / "workspaces"),
            timeout_seconds=30,
            max_bytes=10_000_000,
            keep_workspace=False,
            max_file_bytes=1_000_000,
            max_chunk_chars=800,
            max_supplementary_file_bytes=100_000,
            max_supplementary_total_bytes=1_000_000,
            driver=driver,
            database="neo4j",
            embedding_model="fake",
            embedding_dimensions=384,
            embedder=FakeEmbedder(),
        )
    )

    row = _job_repos(pool, job_id)["backend"]
    repo = asyncio.run(get_repo(pool, ids["backend"]))
    assert repo is not None
    assert repo["status"] == "ready"
    assert row["stage"] == "ready"
    assert row["counts"]["kept"] == 2
    assert row["counts"]["parsed"] == 2
    assert row["counts"]["imports_resolved"] == 1
    assert row["counts"]["calls_unresolved"] == 2
    assert row["counts"]["chunks"] >= 1
    assert row["counts"]["nodes_written"] >= 1
    assert driver.nodes
    assert all(node["repo_id"] == str(ids["backend"]) for node in driver.nodes)
