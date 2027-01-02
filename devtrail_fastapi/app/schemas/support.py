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


class SupportAnalysisOut(BaseModel):
    conversation_id: str
    summary: str
    likely_cause: str
    draft_reply: str
    kb_references: list
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ConversationDetailOut(BaseModel):
    id: str
    subject: str
    text: str
    message_count: int
    contact_name: str = "Anonymous"
    contact_email: str = ""
    analysis: Optional[SupportAnalysisOut] = None
