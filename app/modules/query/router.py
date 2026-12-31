import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException
from neo4j.exceptions import DriverError, Neo4jError

from app.api.deps import get_llm, get_neo4j, get_postgres, get_query_runner, get_source_reader
from app.connectors.llm.base import LLMUsageUnavailable
from app.connectors.llm.connector import LLMConnector
from app.connectors.neo4j import Neo4jConnector
from app.connectors.postgres import PostgresConnector
from app.core.config import Settings, get_settings
from app.engine.query import QueryRunner
from app.engine.retrieval.errors import (
    InvalidPattern,
    RepoNotFound,
    RepoNotReady,
    RetrievalTimeout,
    SnapshotChanged,
    StaleIndex,
)
from app.engine.retrieval.source import SourceReader
from app.engine.store.errors import (
    ConversationBusy,
    ConversationNotFound,
    PostgresUnavailable,
    RepoGone,
    TooManyQueries,
)
from app.modules.query.schemas import (
    ConversationResponse,
    QueryAccepted,
    QueryRequest,
    QueryResponse,
    SearchRequest,
    SearchResponse,
)
from app.modules.query.service import (
    NotConfigured,
    OtherRepos,
    QuotaUsedUp,
    read_conversation,
    read_query,
    search,
    start_query,
    stop_query,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["query"])

# The messages of these errors are written for the caller.
_STATUS_CODES: dict[type[Exception], int] = {
    RepoNotFound: 404,
    RepoGone: 404,
    ConversationNotFound: 404,
    RepoNotReady: 409,
    StaleIndex: 409,
    SnapshotChanged: 409,
    ConversationBusy: 409,
    OtherRepos: 422,
    InvalidPattern: 422,
    QuotaUsedUp: 429,
    TooManyQueries: 429,
    NotConfigured: 503,
    PostgresUnavailable: 503,
    RetrievalTimeout: 503,
}
# These could quote a query or an address, so the caller only learns that something is down.
_OUTAGES = (
    LLMUsageUnavailable,
    DriverError,
    Neo4jError,
    asyncpg.PostgresError,
    asyncpg.InterfaceError,
    OSError,
)


@contextmanager
def _http_errors() -> Iterator[None]:
    try:
        yield
    except tuple(_STATUS_CODES) as error:
        raise HTTPException(_STATUS_CODES[type(error)], str(error)) from error
    except _OUTAGES as error:
        logger.warning("Request failed: %s", type(error).__name__)
        raise HTTPException(503, "A database is unavailable. Try again later") from None


@router.post("/query", response_model=QueryAccepted, status_code=202)
async def create(
    body: QueryRequest,
    postgres: Annotated[PostgresConnector, Depends(get_postgres)],
    neo4j: Annotated[Neo4jConnector, Depends(get_neo4j)],
    llm: Annotated[LLMConnector, Depends(get_llm)],
    reader: Annotated[SourceReader, Depends(get_source_reader)],
    runner: Annotated[QueryRunner, Depends(get_query_runner)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> QueryAccepted:
    with _http_errors():
        return await start_query(
            body,
            pool=postgres.pool,
            neo4j=neo4j,
            llm=llm,
            reader=reader,
            runner=runner,
            settings=settings,
        )


@router.get("/query/{query_id}", response_model=QueryResponse)
async def query_status(
    query_id: UUID, postgres: Annotated[PostgresConnector, Depends(get_postgres)]
) -> QueryResponse:
    with _http_errors():
        return _found(await read_query(postgres.pool, query_id), "Query not found")


@router.post("/query/{query_id}/cancel", response_model=QueryResponse)
async def cancel(
    query_id: UUID,
    postgres: Annotated[PostgresConnector, Depends(get_postgres)],
    runner: Annotated[QueryRunner, Depends(get_query_runner)],
) -> QueryResponse:
    with _http_errors():
        return _found(await stop_query(postgres.pool, query_id, runner), "Query not found")


@router.get("/conversations/{conversation_id}", response_model=ConversationResponse)
async def conversation(
    conversation_id: UUID, postgres: Annotated[PostgresConnector, Depends(get_postgres)]
) -> ConversationResponse:
    with _http_errors():
        found = await read_conversation(postgres.pool, conversation_id)
        return _found(found, "Conversation not found")


@router.post("/search", response_model=SearchResponse)
async def search_code(
    body: SearchRequest,
    postgres: Annotated[PostgresConnector, Depends(get_postgres)],
    neo4j: Annotated[Neo4jConnector, Depends(get_neo4j)],
    reader: Annotated[SourceReader, Depends(get_source_reader)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> SearchResponse:
    with _http_errors():
        return await search(body, pool=postgres.pool, neo4j=neo4j, reader=reader, settings=settings)


def _found[Body](body: Body | None, message: str) -> Body:
    if body is None:
        raise HTTPException(status_code=404, detail=message)
    return body
