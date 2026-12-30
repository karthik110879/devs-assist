from datetime import datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, Field, StringConstraints, model_validator

from app.engine.agent import Mode
from app.engine.graph.schema import SYMBOL_LABELS
from app.engine.query import is_storable

QueryStatus = Literal["queued", "running", "completed", "failed", "cancelled"]


def _require_storable(text: str) -> str:
    if not is_storable(text):
        raise ValueError("The text has characters that cannot be stored")
    return text


def _require_different(repo_ids: list[UUID]) -> list[UUID]:
    if len(set(repo_ids)) != len(repo_ids):
        raise ValueError("Name each repository once")
    return repo_ids


Text = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1), AfterValidator(_require_storable)
]
Question = Annotated[Text, StringConstraints(max_length=4000)]
ShortText = Annotated[Text, StringConstraints(max_length=500)]
RepoIds = Annotated[
    list[UUID], Field(min_length=1, max_length=2), AfterValidator(_require_different)
]


class QueryRequest(BaseModel):
    question: Question
    repo_ids: RepoIds | None = None
    """May be left out in a conversation, which always keeps its repos."""
    mode: Mode = "auto"
    conversation_id: UUID | None = None
    focus_paths: list[ShortText] = Field(default=[], max_length=5)
    allow_clarification: bool = True

    @model_validator(mode="after")
    def _has_repos(self) -> Self:
        if self.repo_ids is None and self.conversation_id is None:
            raise ValueError("repo_ids is required for a new conversation")
        return self


class QueryAccepted(BaseModel):
    query_id: UUID
    conversation_id: UUID
    status: Literal["queued"]


class QueryStep(BaseModel):
    tool: str
    summary: str
    duration_ms: int


class QueryResponse(BaseModel):
    query_id: UUID
    conversation_id: UUID
    status: QueryStatus
    steps: list[QueryStep]
    result: dict[str, Any] | None
    error: str | None
    """Why the query failed."""


class ConversationTurn(BaseModel):
    query_id: UUID
    question: str
    mode: Mode
    status: QueryStatus
    result: dict[str, Any] | None
    error: str | None
    created_at: datetime
    finished_at: datetime | None


class LatestPlan(BaseModel):
    query_id: UUID
    plan: dict[str, Any]


class ConversationResponse(BaseModel):
    conversation_id: UUID
    repo_ids: list[UUID]
    turns: list[ConversationTurn]
    latest_plan: LatestPlan | None


class SearchRequest(BaseModel):
    query: ShortText
    repo_ids: RepoIds
    path: ShortText | None = None
    kinds: list[Literal[SYMBOL_LABELS]] | None = Field(default=None, min_length=1)
    limit: int = Field(default=10, ge=1, le=50)


class SearchHitResponse(BaseModel):
    repo_id: UUID
    name: str
    kind: str
    path: str
    start_line: int
    end_line: int
    preview_line: int
    preview: list[str]
    signals: list[str]
    exact: bool
    score: float


class SearchResponse(BaseModel):
    vectors_used: bool
    hits: list[SearchHitResponse]
