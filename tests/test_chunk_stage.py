import asyncio
import shutil
from pathlib import Path
from uuid import UUID

import pytest
from fake_postgres import FakePostgresPool

from app.engine.chunk.chunker import chunk_repo
from app.engine.chunk.stage import run_chunk_stage
from app.engine.parse.model import ParseResult
from app.engine.parse.parser import parse_file
from app.engine.pipeline import run_ingest_pipeline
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


def test_chunk_stage_merges_counts_and_sets_chunking() -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend")
    repo_id = ids["backend"]
    asyncio.run(update_job_repo_stage(pool, job_id, repo_id, "resolving", counts={"parsed": 2}))

    chunked = asyncio.run(
        run_chunk_stage(pool, job_id, {repo_id: _parsed(repo_id)}, max_chars=800)
    )

    row = _job_repos(pool, job_id)["backend"]
    repo = asyncio.run(get_repo(pool, repo_id))
    assert repo is not None
    assert repo["status"] == "chunking"
    assert row["stage"] == "chunking"
    assert row["counts"]["parsed"] == 2
    assert row["counts"]["function_chunks"] >= 1
    assert chunked[repo_id].chunks


def test_pipeline_stops_at_chunking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pool = FakePostgresPool()
    job_id, _ = _create_job(pool, "backend")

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
        )
    )

    row = _job_repos(pool, job_id)["backend"]
    assert row["stage"] == "chunking"
    assert row["counts"]["kept"] == 2
    assert row["counts"]["parsed"] == 2
    assert row["counts"]["imports_resolved"] == 1
    assert row["counts"]["calls_unresolved"] == 2
    assert row["counts"]["chunks"] >= 1


def test_chunk_stage_skips_failed_repo() -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend", "frontend")
    for repo_id in ids.values():
        asyncio.run(update_job_repo_stage(pool, job_id, repo_id, "failed", error="Resolve failed"))
        asyncio.run(update_repo_status(pool, repo_id, "failed", error="Resolve failed"))

    parsed = {ids["backend"]: _parsed(ids["backend"])}
    chunked = asyncio.run(run_chunk_stage(pool, job_id, parsed, max_chars=800))

    assert chunked == {}
    for row in _job_repos(pool, job_id).values():
        assert row["stage"] == "failed"
        assert row["job_repo_error"] == "Resolve failed"


def test_chunk_stage_isolates_repo_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend", "frontend")
    parsed = {repo_id: _parsed(repo_id) for repo_id in ids.values()}

    def _fail_backend(parse_result: ParseResult, max_chars: int):
        if parse_result is parsed[ids["backend"]]:
            raise RuntimeError("boom")
        return chunk_repo(parse_result, max_chars)

    monkeypatch.setattr("app.engine.chunk.stage.chunk_repo", _fail_backend)
    chunked = asyncio.run(run_chunk_stage(pool, job_id, parsed, max_chars=800))

    rows = _job_repos(pool, job_id)
    assert rows["backend"]["stage"] == "failed"
    assert rows["backend"]["job_repo_error"] == "Chunk failed"
    assert rows["frontend"]["stage"] == "chunking"
    assert set(chunked) == {ids["frontend"]}
