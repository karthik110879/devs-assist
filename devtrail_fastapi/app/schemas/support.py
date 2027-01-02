from datetime import datetime
from typing import Optional

from pydantic import BaseModel


class ConversationOut(BaseModel):
    id: str
    subject: str
    preview: str
    state: str
    updated_at: Optional[int] = None  # Intercom returns a Unix timestamp, not a string
    contact_name: str = "Anonymous"
    contact_email: str = ""
    has_analysis: bool = False


class ConversationMessageOut(BaseModel):
    body: str
    direction: str  # "inbound" (customer) | "outbound" (admin) | "bot" (Fin)
    author_name: Optional[str] = None
    created_at: Optional[int] = None


class VerificationQueryOut(BaseModel):
    type: str  # "sql" | "medplum" | "elasticsearch"
    query: str
    why: str


class SupportAnalysisOut(BaseModel):
    conversation_id: str
    summary: str
    likely_cause: str
    draft_reply: str
    kb_references: list
    verification_queries: list[VerificationQueryOut]
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ConversationDetailOut(BaseModel):
    id: str
    subject: str
    messages: list[ConversationMessageOut]
    message_count: int
    contact_name: str = "Anonymous"
    contact_email: str = ""
    analysis: Optional[SupportAnalysisOut] = None
