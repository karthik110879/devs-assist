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
    """
    CREATE TABLE IF NOT EXISTS conversations (
        conversation_id UUID PRIMARY KEY,
        repo_ids UUID[] NOT NULL CHECK (cardinality(repo_ids) BETWEEN 1 AND 2),
        snapshots JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    # `evidence` holds what the next turn needs to know, as `Memory` in the agent describes it.
    """
    CREATE TABLE IF NOT EXISTS queries (
        query_id UUID PRIMARY KEY,
        conversation_id UUID NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
        request JSONB NOT NULL,
        status TEXT NOT NULL
            CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
        steps JSONB NOT NULL DEFAULT '[]'::jsonb,
        result JSONB,
        evidence JSONB,
        usage JSONB,
        error TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        started_at TIMESTAMPTZ,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        finished_at TIMESTAMPTZ
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS queries_one_active
    ON queries (conversation_id) WHERE status IN ('queued', 'running')
    """,
    """
    CREATE INDEX IF NOT EXISTS queries_by_conversation ON queries (conversation_id, created_at)
    """,
)


async def ensure_schema(pool: Pool) -> None:
    async with pool.acquire() as connection:
        for statement in SCHEMA_STATEMENTS:
            await connection.execute(statement)
    logger.info("Postgres schema ready")
