import asyncio
import logging
from pathlib import Path
from uuid import UUID

import pytest
from fake_postgres import FakePostgresPool

from app.engine.git.clone import workspace_path
from app.engine.parse.model import ParseResult
from app.engine.parse.parser import parse_file
from app.engine.source.stage import run_source_stage
from app.engine.store.postgres import (
    create_ingest_job,
    get_job,
    get_repo,
    update_job_repo_stage,
    update_repo_status,
    upsert_repo_file,
)
from app.engine.store.sources import get_repo_source, list_repo_sources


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


def _prepare(
    pool: FakePostgresPool, tmp_path: Path, job_id: UUID, repo_id: UUID, readme: str
) -> ParseResult:
    workspace = workspace_path(tmp_path, job_id, repo_id)
    workspace.mkdir(parents=True)
    (workspace / "README.md").write_text(readme, encoding="utf-8")
    asyncio.run(
        upsert_repo_file(
            pool, repo_id, "README.md", skipped=True, skip_reason="unsupported_language"
        )
    )
    asyncio.run(
        update_job_repo_stage(pool, job_id, repo_id, "chunking", counts={"chunks": 1})
    )
    asyncio.run(update_repo_status(pool, repo_id, "chunking"))
    return ParseResult(files=[parse_file(str(repo_id), "app.py", "a = 1\n", "python")])


def _run(
    pool: FakePostgresPool, tmp_path: Path, job_id: UUID, parsed: dict[UUID, ParseResult]
) -> None:
    asyncio.run(
        run_source_stage(
            pool,
            job_id,
            parsed,
            workspace_dir=str(tmp_path),
            max_file_bytes=1000,
            max_total_bytes=1000,
        )
    )


def _stages(pool: FakePostgresPool, job_id: UUID) -> dict[str, dict]:
    job = asyncio.run(get_job(pool, job_id))
    assert job is not None
    return {repo["name"]: repo for repo in job["repos"]}


def test_stores_each_repo_and_replaces_on_rerun(tmp_path: Path) -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend", "frontend")
    parsed = {
        repo_id: _prepare(pool, tmp_path, job_id, repo_id, f"{name} docs\n")
        for name, repo_id in ids.items()
    }

    _run(pool, tmp_path, job_id, parsed)

    for name, repo_id in ids.items():
        row = _stages(pool, job_id)[name]
        assert row["stage"] == "chunking"
        assert row["counts"] == {
            "chunks": 1,
            "sources_stored": 2,
            "supplementary_stored": 1,
            "supplementary_skipped": 0,
        }
        listed = asyncio.run(list_repo_sources(pool, repo_id))
        assert [item["path"] for item in listed] == ["README.md", "app.py"]
        assert all("content" not in item for item in listed)
        readme = asyncio.run(get_repo_source(pool, repo_id, "README.md"))
        assert readme is not None
        assert readme["content"] == f"{name} docs\n"

    (workspace_path(tmp_path, job_id, ids["backend"]) / "README.md").unlink()
    _run(pool, tmp_path, job_id, {ids["backend"]: parsed[ids["backend"]]})

    assert asyncio.run(get_repo_source(pool, ids["backend"], "README.md")) is None
    assert asyncio.run(get_repo_source(pool, ids["frontend"], "README.md")) is not None


def test_failure_marks_only_that_repo_and_keeps_content_out_of_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend", "frontend")
    parsed = {
        repo_id: _prepare(pool, tmp_path, job_id, repo_id, "private docs\n")
        for repo_id in ids.values()
    }
    copy = pool.copy_records_to_table

    async def _fail_backend(table_name, *, records, columns):
        if records[0][0] == ids["backend"]:
            raise RuntimeError(f"Failing row contains {records}")
        return await copy(table_name, records=records, columns=columns)

    monkeypatch.setattr(pool, "copy_records_to_table", _fail_backend)
    with caplog.at_level(logging.DEBUG):
        _run(pool, tmp_path, job_id, parsed)

    rows = _stages(pool, job_id)
    backend = asyncio.run(get_repo(pool, ids["backend"]))
    assert rows["backend"]["stage"] == "failed"
    assert rows["backend"]["job_repo_error"] == "Source write failed"
    assert backend is not None
    assert backend["status"] == "failed"
    assert rows["frontend"]["stage"] == "chunking"
    assert rows["frontend"]["counts"]["sources_stored"] == 2
    assert "RuntimeError" in caplog.text
    assert "private docs" not in caplog.text


def test_skips_repo_that_already_failed(tmp_path: Path) -> None:
    pool = FakePostgresPool()
    job_id, ids = _create_job(pool, "backend")
    repo_id = ids["backend"]
    parsed = {repo_id: _prepare(pool, tmp_path, job_id, repo_id, "docs\n")}
    asyncio.run(update_job_repo_stage(pool, job_id, repo_id, "failed", error="Chunk failed"))

    _run(pool, tmp_path, job_id, parsed)

    assert asyncio.run(list_repo_sources(pool, repo_id)) == []
    assert _stages(pool, job_id)["backend"]["job_repo_error"] == "Chunk failed"
