import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel


class TaskCreate(BaseModel):
    title: str
    description: str
    jira_id: Optional[str] = None
    shortcut_story_id: Optional[str] = None
    shortcut_story_url: Optional[str] = None


class TaskOut(BaseModel):
    id: uuid.UUID
    title: str
    description: str
    status: str
    error_message: Optional[str] = None
    created_at: datetime
    has_analysis: bool = False

    model_config = {"from_attributes": True}


class AnswerOut(BaseModel):
    id: int
    question: str
    answer: str
    answered_by_id: uuid.UUID
    answered_at: datetime

    model_config = {"from_attributes": True}


class AnalysisOut(BaseModel):
    id: uuid.UUID
    identified_repos: list
    inaccessible_repos: list
    summary: str
    requirements: list
    acceptance_criteria: list
    gaps: list
    risks: list
    product_questions: list
    answers: list[AnswerOut] = []
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class TaskDetailOut(BaseModel):
    id: uuid.UUID
    title: str
    description: str
    jira_id: Optional[str] = None
    shortcut_story_id: Optional[str] = None
    shortcut_story_url: Optional[str] = None
    attachment: Optional[str] = None
    status: str
    error_message: Optional[str] = None
    created_by_id: uuid.UUID
    created_at: datetime
    updated_at: datetime
    analysis: Optional[AnalysisOut] = None

    model_config = {"from_attributes": True}


class TaskStatusOut(BaseModel):
    task_id: uuid.UUID
    status: str
    error_message: Optional[str] = None


class AnswerIn(BaseModel):
    question: str
    answer: str


class SaveAnswersIn(BaseModel):
    answers: list[AnswerIn]


class ShortcutPreviewOut(BaseModel):
    story_id: str
    name: str
    description: str
    story_type: str
    app_url: str
