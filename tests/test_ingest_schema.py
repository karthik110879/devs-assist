import asyncio

from fake_postgres import FakePostgresPool

from app.engine.store.schema import SCHEMA_STATEMENTS, ensure_schema


def test_schema_sql_creates_ingest_tables() -> None:
    sql = "\n".join(SCHEMA_STATEMENTS)

    assert "CREATE TABLE IF NOT EXISTS repositories" in sql
    assert "CREATE TABLE IF NOT EXISTS ingest_jobs" in sql
    assert "CREATE TABLE IF NOT EXISTS ingest_job_repos" in sql
    assert "CREATE TABLE IF NOT EXISTS repo_files" in sql
    assert "CREATE TABLE IF NOT EXISTS repo_sources" in sql
    assert "CREATE TABLE IF NOT EXISTS llm_usage" in sql
    assert "UNIQUE (git_url, branch)" in sql


def test_ensure_schema_executes_every_statement() -> None:
    pool = FakePostgresPool()

    asyncio.run(ensure_schema(pool))

    executed = [" ".join(statement.split()) for statement in pool.statements]
    expected = [" ".join(statement.split()) for statement in SCHEMA_STATEMENTS]
    assert executed == expected
