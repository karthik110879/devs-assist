import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_async_session
from app.deps import current_active_user, get_user_manager
from app.models.invitation import PendingInvitation
from app.models.project import Project, ProjectMember, ROLES
from app.models.user import User
from app.schemas.invitation import (
    AcceptInviteIn,
    InvitationOut,
    InviteTokenPreviewOut,
    ProjectInviteIn,
    SelfRegisterIn,
)
from app.services.email import send_invite_email

router = APIRouter(tags=["invitations"])

INVITE_EXPIRY_HOURS = 48


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _expiry() -> datetime:
    return _now() + timedelta(hours=INVITE_EXPIRY_HOURS)


async def _get_project_or_404(project_id: uuid.UUID, session: AsyncSession) -> Project:
    result = await session.execute(
        select(Project).where(and_(Project.id == project_id, Project.is_active == True))
    )
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")
    return project


async def _assert_admin(project_id: uuid.UUID, user_id: uuid.UUID, session: AsyncSession):
    result = await session.execute(
        select(ProjectMember).where(
            and_(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == user_id,
                ProjectMember.is_active == True,
                ProjectMember.role == "admin",
            )
        )
    )
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=403, detail="Only project admins can invite users.")


# ── Self Registration ──────────────────────────────────────────────────────────

@router.post("/auth/register/invite", response_model=InvitationOut, status_code=201)
async def self_register(
    body: SelfRegisterIn,
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    """
    Self-registration: user submits their details, receives an invite email
    with a link to set their password and create their account.
    """
    existing = await session.execute(
        select(PendingInvitation).where(
            and_(
                PendingInvitation.email == body.email,
                PendingInvitation.status == "pending",
            )
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=409,
            detail="An invitation is already pending for this email. Check your inbox or use the resend endpoint.",
        )

    user_exists = await session.execute(select(User).where(User.email == body.email))
    if user_exists.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="An account with this email already exists.")

    invite = PendingInvitation(
        first_name=body.first_name,
        last_name=body.last_name,
        email=body.email,
        phone=body.phone,
        expires_at=_expiry(),
    )
    session.add(invite)
    await session.flush()

    invite_link = f"{body.app_base_url.rstrip('/')}/accept-invite/{invite.token}"

    try:
        await send_invite_email(
            to_email=invite.email,
            first_name=invite.first_name,
            invite_link=invite_link,
        )
        invite.email_sent_at = _now()
        invite.email_error = None
    except Exception as exc:
        invite.email_error = str(exc)

    await session.commit()
    await session.refresh(invite)
    return InvitationOut.model_validate(invite)


# ── Project Invite by Admin ────────────────────────────────────────────────────

@router.post("/projects/{project_id}/invitations", response_model=InvitationOut, status_code=201)
async def invite_to_project(
    project_id: uuid.UUID,
    body: ProjectInviteIn,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    """Admin invites a user to a project. The user gets an email to set up their account."""
    if body.role not in ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role. Choose from: {', '.join(ROLES)}")

    project = await _get_project_or_404(project_id, session)
    await _assert_admin(project_id, current_user.id, session)

    existing = await session.execute(
        select(PendingInvitation).where(
            and_(
                PendingInvitation.email == body.email,
                PendingInvitation.project_id == project_id,
                PendingInvitation.status == "pending",
            )
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=409,
            detail="A pending invitation already exists for this email and project.",
        )

    invite = PendingInvitation(
        first_name=body.first_name,
        last_name=body.last_name,
        email=body.email,
        phone=body.phone,
        invited_by_id=current_user.id,
        project_id=project_id,
        project_role=body.role,
        expires_at=_expiry(),
    )
    session.add(invite)
    await session.flush()

    invite_link = f"{body.app_base_url.rstrip('/')}/accept-invite/{invite.token}"
    inviter_name = f"{current_user.first_name} {current_user.last_name}".strip()

    try:
        await send_invite_email(
            to_email=invite.email,
            first_name=invite.first_name,
            invite_link=invite_link,
            invited_by_name=inviter_name,
            project_name=project.name,
        )
        invite.email_sent_at = _now()
        invite.email_error = None
    except Exception as exc:
        invite.email_error = str(exc)

    await session.commit()
    await session.refresh(invite)
    return InvitationOut.model_validate(invite)


# ── Preview token (frontend prefill) ──────────────────────────────────────────

@router.get("/auth/invite/{token}", response_model=InviteTokenPreviewOut)
async def preview_invite(
    token: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    """
    Frontend hits this when the user opens the invite link.
    Returns name/email to pre-fill the set-password form.
    Does not require authentication.
    """
    result = await session.execute(
        select(PendingInvitation).where(PendingInvitation.token == token)
    )
    invite = result.scalar_one_or_none()

    if not invite:
        raise HTTPException(status_code=404, detail="Invitation not found.")
    if invite.status == "accepted":
        raise HTTPException(status_code=410, detail="This invitation has already been used.")
    if invite.status == "cancelled":
        raise HTTPException(status_code=410, detail="This invitation has been cancelled.")
    if invite.expires_at < _now():
        raise HTTPException(status_code=410, detail="This invitation has expired. Please request a new one.")

    project_name = None
    if invite.project_id:
        proj_result = await session.execute(select(Project).where(Project.id == invite.project_id))
        proj = proj_result.scalar_one_or_none()
        project_name = proj.name if proj else None

    return InviteTokenPreviewOut(
        first_name=invite.first_name,
        last_name=invite.last_name,
        email=invite.email,
        is_project_invite=invite.project_id is not None,
        project_name=project_name,
    )


# ── Accept invite — set password, create account ──────────────────────────────

@router.post("/auth/invite/{token}/accept")
async def accept_invite(
    token: uuid.UUID,
    body: AcceptInviteIn,
    session: Annotated[AsyncSession, Depends(get_async_session)],
    user_manager=Depends(get_user_manager),
):
    """
    User sets their password. Account is created using the email from the invite.
    If it was a project invite, the user is auto-added to the project with the specified role.
    """
    result = await session.execute(
        select(PendingInvitation).where(PendingInvitation.token == token)
    )
    invite = result.scalar_one_or_none()

    if not invite:
        raise HTTPException(status_code=404, detail="Invitation not found.")
    if invite.status == "accepted":
        raise HTTPException(status_code=410, detail="This invitation has already been used.")
    if invite.status == "cancelled":
        raise HTTPException(status_code=410, detail="This invitation has been cancelled.")
    if invite.expires_at < _now():
        raise HTTPException(status_code=410, detail="This invitation has expired. Please request a new one.")

    email_taken = await session.execute(select(User).where(User.email == invite.email))
    if email_taken.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="An account with this email already exists.")

    from fastapi_users import schemas as fu_schemas
    from fastapi_users.exceptions import UserAlreadyExists

    class _UserCreate(fu_schemas.BaseUserCreate):
        first_name: str
        last_name: str
        phone: Optional[str] = None

    try:
        user_create = _UserCreate(
            email=invite.email,
            password=body.password,
            first_name=invite.first_name,
            last_name=invite.last_name,
            phone=invite.phone,
            is_verified=True,
        )
        new_user = await user_manager.create(user_create, safe=True)
    except UserAlreadyExists:
        raise HTTPException(status_code=409, detail="An account with this email already exists.")

    # If project invite, auto-add to project
    if invite.project_id and invite.project_role:
        member = ProjectMember(
            project_id=invite.project_id,
            user_id=new_user.id,
            role=invite.project_role,
            is_active=True,
            invited_by_id=invite.invited_by_id,
        )
        session.add(member)

    invite.status = "accepted"
    invite.accepted_by_id = new_user.id
    invite.accepted_at = _now()
    invite.updated_at = _now()

    await session.commit()

    return {"message": "Account created successfully. You can now log in.", "email": invite.email}


# ── Resend invite ──────────────────────────────────────────────────────────────

@router.post("/auth/invite/{token}/resend")
async def resend_invite(
    token: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_async_session)],
    app_base_url: str = Query(default="http://localhost:3000"),
):
    """
    Resend the invite email and reset the 48-hour expiry with a fresh token.
    Can be used by the user (if they lost the email) or triggered by the admin.
    """
    result = await session.execute(
        select(PendingInvitation).where(PendingInvitation.token == token)
    )
    invite = result.scalar_one_or_none()

    if not invite:
        raise HTTPException(status_code=404, detail="Invitation not found.")
    if invite.status == "accepted":
        raise HTTPException(status_code=410, detail="This invitation has already been accepted.")
    if invite.status == "cancelled":
        raise HTTPException(status_code=410, detail="This invitation has been cancelled.")

    invite.token = uuid.uuid4()
    invite.expires_at = _expiry()
    invite.resend_count += 1
    invite.updated_at = _now()
    await session.flush()

    invite_link = f"{app_base_url.rstrip('/')}/accept-invite/{invite.token}"

    project_name = None
    inviter_name = None
    if invite.project_id:
        proj_result = await session.execute(select(Project).where(Project.id == invite.project_id))
        proj = proj_result.scalar_one_or_none()
        project_name = proj.name if proj else None

    if invite.invited_by_id:
        inviter_result = await session.execute(select(User).where(User.id == invite.invited_by_id))
        inviter = inviter_result.scalar_one_or_none()
        if inviter:
            inviter_name = f"{inviter.first_name} {inviter.last_name}".strip()

    try:
        await send_invite_email(
            to_email=invite.email,
            first_name=invite.first_name,
            invite_link=invite_link,
            invited_by_name=inviter_name,
            project_name=project_name,
        )
        invite.email_sent_at = _now()
        invite.email_error = None
    except Exception as exc:
        invite.email_error = str(exc)
        await session.commit()
        raise HTTPException(status_code=502, detail=f"Failed to send email: {exc}")

    await session.commit()
    return {"message": "Invitation resent successfully.", "new_token": str(invite.token)}


# ── List invitations for a project (admin) ────────────────────────────────────

@router.get("/projects/{project_id}/invitations", response_model=list[InvitationOut])
async def list_project_invitations(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    """List all invitations for a project — pending, accepted, cancelled."""
    await _get_project_or_404(project_id, session)
    await _assert_admin(project_id, current_user.id, session)

    result = await session.execute(
        select(PendingInvitation)
        .where(PendingInvitation.project_id == project_id)
        .order_by(PendingInvitation.created_at.desc())
    )
    invites = result.scalars().all()
    return [InvitationOut.model_validate(i) for i in invites]


# ── Cancel an invitation (admin) ──────────────────────────────────────────────

@router.delete("/projects/{project_id}/invitations/{invitation_id}", status_code=204)
async def cancel_invitation(
    project_id: uuid.UUID,
    invitation_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_project_or_404(project_id, session)
    await _assert_admin(project_id, current_user.id, session)

    result = await session.execute(
        select(PendingInvitation).where(
            and_(
                PendingInvitation.id == invitation_id,
                PendingInvitation.project_id == project_id,
            )
        )
    )
    invite = result.scalar_one_or_none()
    if not invite:
        raise HTTPException(status_code=404, detail="Invitation not found.")
    if invite.status == "accepted":
        raise HTTPException(status_code=409, detail="Cannot cancel an already accepted invitation.")

    invite.status = "cancelled"
    invite.updated_at = _now()
    await session.commit()
