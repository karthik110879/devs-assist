import uuid
from datetime import datetime, timezone
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_async_session
from app.deps import current_active_user
from app.models.project import Project, ProjectMember, ROLES, TABS
from app.models.user import User
from app.schemas.project import (
    AddMemberIn,
    MemberOut,
    MembershipOut,
    ProjectCreate,
    ProjectOut,
    ProjectUpdate,
    RoleOut,
    RosterOut,
    SelfEnrollIn,
    TabOut,
    TabsOut,
    UpdateRoleIn,
)

router = APIRouter(tags=["projects"])

ROLE_META = [
    {"value": "admin",             "label": "Admin",             "description": "Can manage project members and settings."},
    {"value": "developer",         "label": "Developer",         "description": "Can access dev assistant and project knowledge."},
    {"value": "qa",                "label": "QA",                "description": "Can access dashboard and project knowledge."},
    {"value": "product",           "label": "Product",           "description": "Can access dashboard, dev assistant and project knowledge."},
    {"value": "support_assistant", "label": "Support Assistant", "description": "Can access the support assistant only."},
]




def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _get_project_or_404(project_id: uuid.UUID, session: AsyncSession) -> Project:
    result = await session.execute(select(Project).where(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Not found.")
    return project


async def _get_member_or_403(
    project_id: uuid.UUID, user_id: uuid.UUID, session: AsyncSession
) -> ProjectMember:
    result = await session.execute(
        select(ProjectMember).where(
            and_(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == user_id,
                ProjectMember.is_active == True,
            )
        )
    )
    member = result.scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=403, detail="You are not a member of this project.")
    return member


async def _member_to_out(member: ProjectMember, session: AsyncSession) -> MemberOut:
    user_result = await session.execute(select(User).where(User.id == member.user_id))
    user = user_result.scalar_one_or_none()
    email = user.email if user else ""
    full_name = f"{user.first_name} {user.last_name}".strip() if user else ""
    return MemberOut(
        id=member.id,
        user_id=member.user_id,
        email=email,
        full_name=full_name,
        role=member.role,
        is_active=member.is_active,
        joined_at=member.joined_at,
        deactivated_at=member.deactivated_at,
    )


# ── Roles ─────────────────────────────────────────────────────────────────────

@router.get("/projects/roles/", response_model=list[RoleOut])
async def list_roles(
    current_user: Annotated[User, Depends(current_active_user)],
):
    return ROLE_META


# ── Default tabs (no project) ──────────────────────────────────────────────────

@router.get("/projects/me/tabs/", response_model=TabsOut)
async def default_tabs(
    current_user: Annotated[User, Depends(current_active_user)],
):
    return TabsOut(project_id=None, role=None, tabs=[TabOut(key="dashboard", label="Dashboard")])


# ── My memberships ─────────────────────────────────────────────────────────────

@router.get("/projects/me/memberships/", response_model=list[MembershipOut])
async def my_memberships(
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    result = await session.execute(
        select(ProjectMember, Project)
        .join(Project, ProjectMember.project_id == Project.id)
        .where(
            and_(
                ProjectMember.user_id == current_user.id,
                ProjectMember.is_active == True,
                Project.is_active == True,
            )
        )
    )
    rows = result.all()
    return [
        MembershipOut(
            project_id=member.project_id,
            name=project.name,
            description=project.description,
            role=member.role,
            joined_at=member.joined_at,
        )
        for member, project in rows
    ]


@router.post("/projects/me/memberships/", response_model=MembershipOut, status_code=201)
async def self_enroll(
    body: SelfEnrollIn,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    if body.role not in ROLES:
        raise HTTPException(status_code=400, detail=f"Role must be one of: {', '.join(ROLES)}")

    project = await _get_project_or_404(body.project_id, session)
    if not project.is_active:
        raise HTTPException(status_code=400, detail="Project is not active.")

    existing = await session.execute(
        select(ProjectMember).where(
            and_(
                ProjectMember.project_id == body.project_id,
                ProjectMember.user_id == current_user.id,
            )
        )
    )
    member = existing.scalar_one_or_none()

    if member and member.is_active:
        raise HTTPException(status_code=400, detail="You are already a member of this project.")

    if member:
        member.is_active = True
        member.role = body.role
        member.joined_at = _now()
        member.deactivated_at = None
    else:
        member = ProjectMember(
            project_id=body.project_id,
            user_id=current_user.id,
            role=body.role,
            joined_at=_now(),
        )
        session.add(member)

    await session.commit()
    await session.refresh(member)

    return MembershipOut(
        project_id=member.project_id,
        name=project.name,
        description=project.description,
        role=member.role,
        joined_at=member.joined_at,
    )


@router.delete("/projects/me/memberships/{project_id}/leave/", status_code=204)
async def leave_project(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    member = await _get_member_or_403(project_id, current_user.id, session)
    member.is_active = False
    member.deactivated_at = _now()
    member.deactivated_by_id = current_user.id
    await session.commit()


# ── Projects CRUD ──────────────────────────────────────────────────────────────

@router.get("/projects/", response_model=list[ProjectOut])
async def list_projects(
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    result = await session.execute(
        select(Project)
        .join(ProjectMember, ProjectMember.project_id == Project.id)
        .where(
            and_(
                ProjectMember.user_id == current_user.id,
                ProjectMember.is_active == True,
                Project.is_active == True,
            )
        )
    )
    projects = result.scalars().all()

    out = []
    for p in projects:
        count_result = await session.execute(
            select(func.count()).where(
                and_(ProjectMember.project_id == p.id, ProjectMember.is_active == True)
            )
        )
        count = count_result.scalar_one()
        out.append(ProjectOut(
            id=p.id,
            name=p.name,
            description=p.description,
            is_active=p.is_active,
            created_at=p.created_at,
            member_count=count,
        ))
    return out


@router.post("/projects/", response_model=ProjectOut, status_code=201)
async def create_project(
    body: ProjectCreate,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    project = Project(
        name=body.name,
        description=body.description,
        created_by_id=current_user.id,
    )
    session.add(project)
    await session.flush()

    member = ProjectMember(
        project_id=project.id,
        user_id=current_user.id,
        role="developer",
        joined_at=_now(),
    )
    session.add(member)
    await session.commit()
    await session.refresh(project)

    return ProjectOut(
        id=project.id,
        name=project.name,
        description=project.description,
        is_active=project.is_active,
        created_at=project.created_at,
        member_count=1,
    )


@router.get("/projects/{project_id}/", response_model=ProjectOut)
async def get_project(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_member_or_403(project_id, current_user.id, session)
    project = await _get_project_or_404(project_id, session)

    count_result = await session.execute(
        select(func.count()).where(
            and_(ProjectMember.project_id == project_id, ProjectMember.is_active == True)
        )
    )
    count = count_result.scalar_one()

    return ProjectOut(
        id=project.id,
        name=project.name,
        description=project.description,
        is_active=project.is_active,
        created_at=project.created_at,
        member_count=count,
    )


@router.patch("/projects/{project_id}/", response_model=ProjectOut)
async def update_project(
    project_id: uuid.UUID,
    body: ProjectUpdate,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    project = await _get_project_or_404(project_id, session)
    if project.created_by_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the project creator can update this project.")

    if body.name is not None:
        project.name = body.name
    if body.description is not None:
        project.description = body.description

    await session.commit()
    await session.refresh(project)
    return ProjectOut(
        id=project.id,
        name=project.name,
        description=project.description,
        is_active=project.is_active,
        created_at=project.created_at,
    )


@router.delete("/projects/{project_id}/")
async def deactivate_project(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    project = await _get_project_or_404(project_id, session)
    if project.created_by_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the project creator can deactivate this project.")

    project.is_active = False
    await session.commit()
    return {"message": "Project deactivated."}


# ── Members ────────────────────────────────────────────────────────────────────

@router.get("/projects/{project_id}/members/", response_model=list[MemberOut])
async def list_members(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_member_or_403(project_id, current_user.id, session)

    result = await session.execute(
        select(ProjectMember).where(
            and_(ProjectMember.project_id == project_id, ProjectMember.is_active == True)
        )
    )
    members = result.scalars().all()
    return [await _member_to_out(m, session) for m in members]


@router.post("/projects/{project_id}/members/", response_model=MemberOut)
async def add_member(
    project_id: uuid.UUID,
    body: AddMemberIn,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    project = await _get_project_or_404(project_id, session)
    if project.created_by_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the project creator can add members.")

    if body.role not in ROLES:
        raise HTTPException(status_code=400, detail=f"Role must be one of: {', '.join(ROLES)}")

    user_result = await session.execute(select(User).where(User.email == body.email))
    target_user = user_result.scalar_one_or_none()
    if not target_user:
        raise HTTPException(status_code=404, detail="User with that email not found.")

    existing = await session.execute(
        select(ProjectMember).where(
            and_(ProjectMember.project_id == project_id, ProjectMember.user_id == target_user.id)
        )
    )
    member = existing.scalar_one_or_none()

    if member and member.is_active:
        raise HTTPException(status_code=400, detail="User is already an active member of this project.")

    if member:
        member.is_active = True
        member.role = body.role
        member.joined_at = _now()
        member.deactivated_at = None
        member.invited_by_id = current_user.id
    else:
        member = ProjectMember(
            project_id=project_id,
            user_id=target_user.id,
            role=body.role,
            invited_by_id=current_user.id,
            joined_at=_now(),
        )
        session.add(member)

    await session.commit()
    await session.refresh(member)
    return await _member_to_out(member, session)


@router.patch("/projects/{project_id}/members/{user_id}/", response_model=MemberOut)
async def update_member_role(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    body: UpdateRoleIn,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    project = await _get_project_or_404(project_id, session)
    if project.created_by_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the project creator can change roles.")

    if body.role not in ROLES:
        raise HTTPException(status_code=400, detail=f"Role must be one of: {', '.join(ROLES)}")

    result = await session.execute(
        select(ProjectMember).where(
            and_(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == user_id,
                ProjectMember.is_active == True,
            )
        )
    )
    member = result.scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=404, detail="Not found.")

    member.role = body.role
    await session.commit()
    await session.refresh(member)
    return await _member_to_out(member, session)


@router.delete("/projects/{project_id}/members/{user_id}/")
async def deactivate_member(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    project = await _get_project_or_404(project_id, session)
    is_creator = project.created_by_id == current_user.id
    is_self = current_user.id == user_id

    if not is_creator and not is_self:
        raise HTTPException(status_code=403, detail="You can only remove yourself or be removed by the project creator.")

    result = await session.execute(
        select(ProjectMember).where(
            and_(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == user_id,
                ProjectMember.is_active == True,
            )
        )
    )
    member = result.scalar_one_or_none()
    if not member:
        raise HTTPException(status_code=404, detail="Not found.")

    member.is_active = False
    member.deactivated_at = _now()
    member.deactivated_by_id = current_user.id
    await session.commit()
    return {"message": "Member deactivated from project."}


@router.get("/projects/{project_id}/members/all/", response_model=RosterOut)
async def roster(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    member = await _get_member_or_403(project_id, current_user.id, session)
    if member.role != "admin":
        raise HTTPException(status_code=403, detail="Only admins can view the full roster.")

    result = await session.execute(
        select(ProjectMember).where(ProjectMember.project_id == project_id)
    )
    all_members = result.scalars().all()

    active = [m for m in all_members if m.is_active]
    inactive = [m for m in all_members if not m.is_active]

    out_members = [await _member_to_out(m, session) for m in all_members]
    return RosterOut(total_active=len(active), total_inactive=len(inactive), members=out_members)


# ── Membership & tabs ─────────────────────────────────────────────────────────

@router.get("/projects/{project_id}/membership/")
async def my_project_membership(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    member = await _get_member_or_403(project_id, current_user.id, session)
    return {"project_id": str(project_id), "role": member.role}


@router.get("/projects/{project_id}/tabs/", response_model=TabsOut)
async def project_tabs(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    member = await _get_member_or_403(project_id, current_user.id, session)
    role = member.role
    visible = [
        TabOut(key=t["key"], label=t["label"])
        for t in TABS
        if role in t["allowed_roles"]
    ]
    return TabsOut(project_id=project_id, role=role, tabs=visible)
