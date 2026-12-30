from collections.abc import Sequence
from uuid import UUID

from asyncpg import Pool

from app.connectors.llm.connector import LLMConnector
from app.connectors.neo4j import Neo4jConnector
from app.core.config import Settings
from app.engine.agent import Budget, Toolbox
from app.engine.query import QueryJob, QueryRunner
from app.engine.retrieval.errors import RepoNotFound
from app.engine.retrieval.scope import PinnedRepo, open_scope, verify_scope
from app.engine.retrieval.search import hybrid_search
from app.engine.retrieval.source import SourceReader
from app.engine.store.conversations import (
    cancel_query,
    create_query,
    get_conversation,
    get_query,
    list_turns,
)
from app.engine.store.errors import ConversationNotFound
from app.engine.store.postgres import get_repo, require_pool
from app.modules.query.schemas import (
    ConversationResponse,
    ConversationTurn,
    LatestPlan,
    QueryAccepted,
    QueryRequest,
    QueryResponse,
    SearchHitResponse,
    SearchRequest,
    SearchResponse,
)


class NotConfigured(Exception):
    """A service that this request needs has no settings."""


class OtherRepos(Exception):
    """The request names repos that are not those of its conversation."""


class QuotaUsedUp(Exception):
    """No LLM request is left today."""


def query_budgets(settings: Settings) -> tuple[Budget, Budget]:
    """The limits for an answer and for a plan."""
    shared = {
        "tokens": settings.query_max_tokens,
        "context_tokens": settings.query_max_context_tokens,
    }
    answer = Budget(
        requests=settings.query_answer_max_requests,
        tool_calls=settings.query_answer_max_tool_calls,
        seconds=settings.query_answer_max_seconds,
        review_rounds=settings.query_answer_review_rounds,
        **shared,
    )
    plan = Budget(
        requests=settings.query_plan_max_requests,
        tool_calls=settings.query_plan_max_tool_calls,
        seconds=settings.query_plan_max_seconds,
        review_rounds=settings.query_plan_review_rounds,
        **shared,
    )
    return answer, plan


async def start_query(
    request: QueryRequest,
    *,
    pool: Pool | None,
    neo4j: Neo4jConnector,
    llm: LLMConnector,
    reader: SourceReader,
    runner: QueryRunner,
    settings: Settings,
) -> QueryAccepted:
    require_pool(pool)
    if neo4j.driver is None:
        raise NotConfigured("Neo4j is not configured")
    model = llm.model
    if model is None:
        raise NotConfigured("The LLM is not configured")

    repo_ids = await _choose_repos(pool, request)
    repos = await open_scope(pool, neo4j.driver, neo4j.database, repo_ids, settings.embedding_model)
    if await llm.requests_left() == 0:
        raise QuotaUsedUp("The daily LLM quota is used up. Try again tomorrow or use another model")

    toolbox = Toolbox(
        repos,
        reader=reader,
        pool=pool,
        driver=neo4j.driver,
        database=neo4j.database,
        model_name=settings.embedding_model,
        dimensions=settings.embedding_dimensions,
    )
    query_id, conversation_id = await create_query(
        pool,
        conversation_id=request.conversation_id,
        repo_ids=repo_ids,
        snapshots=[_snapshot(repo) for repo in repos],
        request=request.model_dump(mode="json"),
        max_active=settings.query_max_concurrent,
    )
    # No await from here on. A query that is saved must also be started.
    budget, plan_budget = query_budgets(settings)
    job = QueryJob(
        query_id,
        conversation_id,
        request.question,
        repos,
        request.mode,
        tuple(request.focus_paths),
        request.allow_clarification,
        budget,
        plan_budget,
    )
    runner.start(job, toolbox, model)
    return QueryAccepted(query_id=query_id, conversation_id=conversation_id, status="queued")


async def _choose_repos(pool: Pool | None, request: QueryRequest) -> Sequence[UUID]:
    if request.conversation_id is None:
        return request.repo_ids or []
    conversation = await get_conversation(pool, request.conversation_id)
    if conversation is None:
        raise ConversationNotFound("Conversation not found")
    repo_ids = conversation["repo_ids"]
    if request.repo_ids is not None and set(request.repo_ids) != set(repo_ids):
        for repo_id in request.repo_ids:
            if await get_repo(pool, repo_id) is None:
                raise RepoNotFound("Repository not found")
        raise OtherRepos("A conversation keeps its repositories. Leave out repo_ids")
    return repo_ids


def _snapshot(repo: PinnedRepo) -> dict[str, str | None]:
    ingested = repo.last_ingested_at
    return {
        "repo_id": str(repo.repo_id),
        "commit_sha": repo.commit_sha,
        "last_ingested_at": ingested.isoformat() if ingested else None,
    }


async def read_query(pool: Pool | None, query_id: UUID) -> QueryResponse | None:
    row = await get_query(pool, query_id)
    return QueryResponse.model_validate(row) if row else None


async def stop_query(
    pool: Pool | None, query_id: UUID, runner: QueryRunner
) -> QueryResponse | None:
    """Cancel a query that has not ended, and return it as it is now."""
    if await cancel_query(pool, query_id):
        runner.cancel(query_id)
    return await read_query(pool, query_id)


async def read_conversation(
    pool: Pool | None, conversation_id: UUID
) -> ConversationResponse | None:
    conversation = await get_conversation(pool, conversation_id)
    if conversation is None:
        return None
    turns = await list_turns(pool, conversation_id)
    plans = [
        LatestPlan(query_id=turn["query_id"], plan=turn["result"]["plan"])
        for turn in turns
        if turn["result"] and turn["result"]["plan"]
    ]
    return ConversationResponse(
        conversation_id=conversation_id,
        repo_ids=conversation["repo_ids"],
        turns=[
            ConversationTurn(
                **turn, question=turn["request"]["question"], mode=turn["request"]["mode"]
            )
            for turn in turns
        ],
        latest_plan=plans[-1] if plans else None,
    )


async def search(
    request: SearchRequest,
    *,
    pool: Pool | None,
    neo4j: Neo4jConnector,
    reader: SourceReader,
    settings: Settings,
) -> SearchResponse:
    require_pool(pool)
    if neo4j.driver is None:
        raise NotConfigured("Neo4j is not configured")
    repos = await open_scope(
        pool, neo4j.driver, neo4j.database, request.repo_ids, settings.embedding_model
    )
    found = await hybrid_search(
        reader,
        neo4j.driver,
        neo4j.database,
        repos,
        request.query,
        model_name=settings.embedding_model,
        dimensions=settings.embedding_dimensions,
        path=request.path,
        kinds=request.kinds,
        limit=request.limit,
    )
    await verify_scope(pool, repos)
    return SearchResponse(
        vectors_used=found.vectors_used,
        hits=[
            SearchHitResponse(
                repo_id=hit.repo.repo_id,
                name=hit.name,
                kind=hit.kind,
                path=hit.path,
                start_line=hit.start_line,
                end_line=hit.end_line,
                preview_line=hit.preview_line,
                preview=list(hit.preview),
                signals=list(hit.signals),
                exact=hit.exact,
                score=hit.score,
            )
            for hit in found.hits
        ],
    )
