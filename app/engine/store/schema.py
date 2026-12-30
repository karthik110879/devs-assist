import logging

from asyncpg import Pool

logger = logging.getLogger(__name__)

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS repositories (
        repo_id UUID PRIMARY KEY,
        name TEXT NOT NULL,
        git_url TEXT NOT NULL,
        branch TEXT NOT NULL DEFAULT '',
        commit_sha TEXT,
        status TEXT NOT NULL,
        last_ingested_at TIMESTAMPTZ,
        error TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (git_url, branch)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ingest_jobs (
        job_id UUID PRIMARY KEY,
        status TEXT NOT NULL,
        requested_payload JSONB NOT NULL,
        error TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ingest_job_repos (
        job_id UUID NOT NULL REFERENCES ingest_jobs(job_id) ON DELETE CASCADE,
        repo_id UUID NOT NULL REFERENCES repositories(repo_id) ON DELETE CASCADE,
        stage TEXT NOT NULL,
        counts JSONB NOT NULL DEFAULT '{}'::jsonb,
        error TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (job_id, repo_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS repo_files (
        repo_id UUID NOT NULL REFERENCES repositories(repo_id) ON DELETE CASCADE,
        path TEXT NOT NULL,
        language TEXT,
        content_hash TEXT,
        skipped BOOLEAN NOT NULL DEFAULT false,
        skip_reason TEXT,
        PRIMARY KEY (repo_id, path)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS repo_sources (
        repo_id UUID NOT NULL REFERENCES repositories(repo_id) ON DELETE CASCADE,
        path TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('code', 'doc', 'config')),
        language TEXT NOT NULL,
        line_count INTEGER NOT NULL,
        content TEXT NOT NULL,
        PRIMARY KEY (repo_id, path)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS llm_usage (
        provider TEXT NOT NULL,
        model TEXT NOT NULL,
        day DATE NOT NULL,
        requests INTEGER NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (provider, model, day)
    )
    """,
)


async def ensure_schema(pool: Pool) -> None:
    async with pool.acquire() as connection:
        for statement in SCHEMA_STATEMENTS:
            await connection.execute(statement)
    logger.info("Postgres schema ready")
