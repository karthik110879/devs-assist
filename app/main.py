import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.router import api_router
from app.connectors.neo4j import Neo4jConnector
from app.connectors.postgres import PostgresConnector
from app.connectors.registry import build_registry
from app.core.config import get_settings
from app.core.errors import register_exception_handlers
from app.core.logging import RequestIdMiddleware, setup_logging
from app.engine.graph.schema import ensure_schema as ensure_graph_schema
from app.engine.query import QueryRunner
from app.engine.retrieval.source import SourceReader
from app.engine.store.conversations import fail_interrupted_queries
from app.engine.store.postgres import fail_interrupted_ingests
from app.engine.store.schema import ensure_schema

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    registry = build_registry(settings)
    app.state.registry = registry
    await registry.start()
    postgres = cast(PostgresConnector, registry.get("postgres"))
    if postgres.pool is not None:
        try:
            await ensure_schema(postgres.pool)
        except Exception:
            logger.exception("Failed to apply Postgres schema")
        # Ingest runs in this process, so anything unfinished at startup is stale.
        try:
            interrupted = await fail_interrupted_ingests(postgres.pool)
            if interrupted:
                logger.warning("Marked %d interrupted repo ingest(s) as failed", interrupted)
        except Exception:
            logger.exception("Failed to clean up interrupted ingests")
        try:
            interrupted = await fail_interrupted_queries(postgres.pool)
            if interrupted:
                logger.warning("Marked %d interrupted queries as failed", interrupted)
        except Exception:
            logger.exception("Failed to clean up interrupted queries")
    app.state.source_reader = SourceReader(postgres.pool)
    app.state.query_runner = QueryRunner()
    neo4j = cast(Neo4jConnector, registry.get("neo4j"))
    if neo4j.driver is not None:
        try:
            await ensure_graph_schema(
                neo4j.driver,
                neo4j.database,
                settings.embedding_dimensions,
            )
        except Exception:
            logger.exception("Failed to apply Neo4j schema")
    try:
        yield
    finally:
        # First, because a query that is stopped still has to be marked in Postgres.
        await app.state.query_runner.stop(postgres.pool)
        await registry.stop()


def create_app() -> FastAPI:
    settings = get_settings()
    setup_logging(settings)

    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RequestIdMiddleware)
    register_exception_handlers(app)
    app.include_router(api_router, prefix="/api/v1")
    return app


app = create_app()
