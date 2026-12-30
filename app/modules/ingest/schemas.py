from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


def _blank_to_none(value: object) -> object:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


class IngestRepoRequest(BaseModel):
    git_url: str
    branch: str | None = None
    name: str | None = None

    @field_validator("git_url", "branch", "name", mode="before")
    @classmethod
    def _strip_optional_text(cls, value: object) -> object:
        return _blank_to_none(value)


class IngestRequest(BaseModel):
    repos: list[IngestRepoRequest] = Field(min_length=1, max_length=2)


class IngestAccepted(BaseModel):
    job_id: UUID
    status: Literal["queued"]


class JobRepoStatus(BaseModel):
    repo_id: UUID
    name: str
    git_url: str
    branch: str
    commit_sha: str | None
    status: str
    last_ingested_at: datetime | None
    error: str | None
    stage: str
    counts: dict[str, Any]
    job_repo_error: str | None = None


class JobStatusResponse(BaseModel):
    job_id: UUID
    status: str
    requested_payload: dict[str, Any]
    error: str | None
    created_at: datetime
    updated_at: datetime
    repos: list[JobRepoStatus]


class RepoResponse(BaseModel):
    repo_id: UUID
    name: str
    git_url: str
    branch: str
    commit_sha: str | None
    status: str
    last_ingested_at: datetime | None
    error: str | None
    created_at: datetime
    updated_at: datetime


class RepoListResponse(BaseModel):
    repos: list[RepoResponse]
