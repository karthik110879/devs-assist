import asyncio
import logging
from typing import Any
from uuid import UUID

from asyncpg import Pool
from neo4j import AsyncDriver

from app.engine.chunk.model import ChunkResult
from app.engine.embed.errors import EmbeddingDimensionError, EmbeddingModelError
from app.engine.embed.model import Embedder
from app.engine.embed.runtime import load_embedder
from app.engine.embed.writer import write_chunk_embeddings, write_embedding_model
from app.engine.graph.errors import Neo4jUnavailable
from app.engine.store.postgres import get_job, update_job_repo_stage, update_repo_status

logger = logging.getLogger(__name__)


async def run_embed_stage(
    pool: Pool | None,
    job_id: UUID,
    chunked: dict[UUID, ChunkResult],
    *,
    driver: AsyncDriver | None,
    database: str,
    model_name: str,
    dimensions: int,
    embedder: Embedder | None = None,
) -> None:
    job = await get_job(pool, job_id)
    if job is None:
        logger.warning("Embed stage skipped; job %s was not found", job_id)
        return

    for repo in job["repos"]:
        repo_id = repo["repo_id"]
        if repo_id not in chunked:
            continue
        await _embed_one_repo(
            pool,
            job_id,
            repo,
            chunked[repo_id],
            driver=driver,
            database=database,
            model_name=model_name,
            dimensions=dimensions,
            embedder=embedder,
        )


async def _embed_one_repo(
    pool: Pool | None,
    job_id: UUID,
    repo: dict[str, Any],
    chunked: ChunkResult,
    *,
    driver: AsyncDriver | None,
    database: str,
    model_name: str,
    dimensions: int,
    embedder: Embedder | None,
) -> None:
    repo_id = repo["repo_id"]
    if repo.get("stage") == "failed" or repo.get("status") == "failed":
        return

    logger.info("Embedding job_id=%s repo_id=%s", job_id, repo_id)
    await update_job_repo_stage(pool, job_id, repo_id, "embedding")
    await update_repo_status(pool, repo_id, "embedding")

    try:
        if driver is None:
            raise Neo4jUnavailable("Neo4j is not configured")
        active = embedder if embedder is not None else load_embedder(model_name, dimensions)
        if active.dimensions != dimensions:
            raise EmbeddingDimensionError("Embedding dimensions do not match")
        texts = [chunk.text for chunk in chunked.chunks if chunk.repo_id == str(repo_id)]
        vectors = await asyncio.to_thread(active.embed_texts, texts)
        bad_length = any(len(vector) != dimensions for vector in vectors)
        if len(vectors) != len(texts) or bad_length:
            raise EmbeddingDimensionError("Embedding dimensions do not match")
        rows = [
            {"id": chunk.id, "embedding": vector}
            for chunk, vector in zip(
                (chunk for chunk in chunked.chunks if chunk.repo_id == str(repo_id)),
                vectors,
                strict=True,
            )
        ]
        written = await write_chunk_embeddings(driver, database, rows)
        await write_embedding_model(driver, database, str(repo_id), model_name)
    except Neo4jUnavailable:
        await _mark_failed(pool, job_id, repo_id, "Neo4j is not configured")
        return
    except EmbeddingModelError:
        await _mark_failed(pool, job_id, repo_id, "Embedding model failed")
        return
    except EmbeddingDimensionError:
        await _mark_failed(pool, job_id, repo_id, "Embedding dimensions do not match")
        return
    except Exception:
        logger.exception("Embedding failed for job_id=%s repo_id=%s", job_id, repo_id)
        await _mark_failed(pool, job_id, repo_id, "Embedding failed")
        return

    merged = dict(repo.get("counts") or {})
    merged["embeddings_written"] = written
    await update_job_repo_stage(pool, job_id, repo_id, "ready", counts=merged)
    await update_repo_status(pool, repo_id, "ready")
    logger.info("Embedded job_id=%s repo_id=%s", job_id, repo_id)


async def _mark_failed(
    pool: Pool | None,
    job_id: UUID,
    repo_id: UUID,
    error: str,
) -> None:
    await update_job_repo_stage(pool, job_id, repo_id, "failed", error=error)
    await update_repo_status(pool, repo_id, "failed", error=error)
    logger.warning("Embedding failed for job_id=%s repo_id=%s", job_id, repo_id)
