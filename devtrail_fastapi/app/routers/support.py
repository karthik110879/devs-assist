from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session_maker, get_async_session
from app.deps import current_active_user
from app.models.support import SupportAnalysis
from app.models.user import User
from app.schemas.support import (
    ConversationDetailOut,
    ConversationMessageOut,
    ConversationOut,
    SupportAnalysisOut,
)
from app.services.support_analysis import (
    analyze_conversation,
    fetch_conversation_detail,
    fetch_recent_conversations,
)

router = APIRouter(prefix="/support", tags=["support"])


def _analysis_to_out(analysis: SupportAnalysis) -> SupportAnalysisOut:
    return SupportAnalysisOut(
        conversation_id=analysis.conversation_id,
        summary=analysis.summary,
        likely_cause=analysis.likely_cause,
        draft_reply=analysis.draft_reply,
        kb_references=analysis.kb_references,
        verification_queries=analysis.verification_queries,
        created_at=analysis.created_at,
        updated_at=analysis.updated_at,
    )


@router.get("/conversations", response_model=list[ConversationOut])
async def list_conversations(
    session: Annotated[AsyncSession, Depends(get_async_session)],
    current_user: Annotated[User, Depends(current_active_user)],
    limit: int = 10,
):
    """Always fetched live from Intercom. Nothing here is a write, and the conversation list is
    never cached — only whether each one already has a stored analysis is looked up locally."""
    try:
        conversations = await fetch_recent_conversations(limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    ids = [c["id"] for c in conversations]
    result = await session.execute(
        select(SupportAnalysis.conversation_id).where(SupportAnalysis.conversation_id.in_(ids))
    )
    analysed_ids = {row[0] for row in result.all()}

    return [
        ConversationOut(
            id=c["id"],
            subject=c["source_subject"],
            preview=c["source_body"][:200],
            state=c["state"],
            updated_at=c["updated_at"],
            contact_name=c["contact_name"],
            contact_email=c["contact_email"],
            has_analysis=c["id"] in analysed_ids,
        )
        for c in conversations
    ]


@router.get("/conversations/{conversation_id}", response_model=ConversationDetailOut)
async def get_conversation(
    conversation_id: str,
    session: Annotated[AsyncSession, Depends(get_async_session)],
    current_user: Annotated[User, Depends(current_active_user)],
):
    try:
        detail = await fetch_conversation_detail(conversation_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    result = await session.execute(
        select(SupportAnalysis).where(SupportAnalysis.conversation_id == conversation_id)
    )
    analysis = result.scalar_one_or_none()

    return ConversationDetailOut(
        id=detail["id"],
        subject=detail["subject"],
        messages=[ConversationMessageOut(**m) for m in detail["messages"]],
        message_count=detail["message_count"],
        contact_name=detail["contact_name"],
        contact_email=detail["contact_email"],
        analysis=_analysis_to_out(analysis) if analysis else None,
    )


@router.post("/conversations/{conversation_id}/analyze", response_model=SupportAnalysisOut)
async def analyze(
    conversation_id: str,
    current_user: Annotated[User, Depends(current_active_user)],
):
    """Runs the analysis and stores it. This never calls Intercom's reply endpoint — draft_reply
    is for a human to read and send themselves, same as the rest of this slice. GitHub is only
    required when a fresh analysis actually needs to run — a cached, unchanged one is returned
    without it."""
    try:
        analysis = await analyze_conversation(
            conversation_id, current_user.github_access_token, async_session_maker
        )
    except PermissionError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return _analysis_to_out(analysis)
