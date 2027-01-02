import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from app.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class SupportAnalysis(Base):
    """One row per analysed support conversation. The conversation itself is never stored here,
    only the analysis, keyed by the source's conversation id, with a freshness marker."""

    __tablename__ = "support_analyses"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    source: Mapped[str] = mapped_column(String(20), default="intercom")
    analyzed_message_count: Mapped[int] = mapped_column(Integer, default=0)
    summary: Mapped[str] = mapped_column(Text, default="")
    likely_cause: Mapped[str] = mapped_column(Text, default="")
    draft_reply: Mapped[str] = mapped_column(Text, default="")
    kb_references: Mapped[list] = mapped_column(JSON, default=list)
    # Each item: {"type": "sql"|"medplum"|"elasticsearch", "query": "...", "why": "..."} — a
    # read-only query a human can run in the prod console to verify the AI's theory. Never
    # executed by this app; draft_reply and these queries are both for a human to act on.
    verification_queries: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
