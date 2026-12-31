import asyncio
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, UploadFile
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_async_session, async_session_maker
from app.deps import current_active_user
from app.models.project import ProjectMember
from app.models.task import ProductAnswer, Task, TaskAnalysis
from app.models.user import User
from app.schemas.task import (
    AnalysisOut,
    AnswerOut,
    SaveAnswersIn,
    ShortcutPreviewOut,
    TaskCreate,
    TaskDetailOut,
    TaskOut,
    TaskStatusOut,
)
from app.services.task_analysis import analyse_task, fetch_shortcut_story, parse_shortcut_story_id
from app.crypto import decrypt_token

router = APIRouter(tags=["tasks"])

MEDIA_DIR = Path("media")
MEDIA_DIR.mkdir(exist_ok=True)




def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _assert_member(project_id: uuid.UUID, user_id: uuid.UUID, session: AsyncSession) -> ProjectMember:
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


async def _get_task_or_404(task_id: uuid.UUID, project_id: uuid.UUID, session: AsyncSession) -> Task:
    result = await session.execute(
        select(Task).where(and_(Task.id == task_id, Task.project_id == project_id))
    )
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Not found.")
    return task


def _task_to_out(task: Task) -> TaskOut:
    return TaskOut(
        id=task.id,
        title=task.title,
        description=task.description,
        status=task.status,
        error_message=task.error_message,
        created_at=task.created_at,
        has_analysis=task.analysis is not None,
    )


def _analysis_to_out(analysis: TaskAnalysis) -> AnalysisOut:
    return AnalysisOut(
        id=analysis.id,
        identified_repos=analysis.identified_repos,
        inaccessible_repos=analysis.inaccessible_repos,
        summary=analysis.summary,
        requirements=analysis.requirements,
        acceptance_criteria=analysis.acceptance_criteria,
        gaps=analysis.gaps,
        risks=analysis.risks,
        product_questions=analysis.product_questions,
        answers=[
            AnswerOut(
                id=a.id,
                question=a.question,
                answer=a.answer,
                answered_by_id=a.answered_by_id,
                answered_at=a.answered_at,
            )
            for a in (analysis.answers or [])
        ],
        created_at=analysis.created_at,
        updated_at=analysis.updated_at,
    )


# ── Shortcut preview ───────────────────────────────────────────────────────────

@router.get("/projects/shortcut/preview/", response_model=ShortcutPreviewOut)
async def shortcut_preview(
    url: str = Query(..., description="Shortcut story URL or bare story ID"),
    current_user: Annotated[User, Depends(current_active_user)] = None,
):
    if not current_user.shortcut_connected:
        raise HTTPException(status_code=400, detail="Shortcut is not connected.")

    story_id = parse_shortcut_story_id(url)
    if not story_id:
        raise HTTPException(status_code=400, detail="Could not extract story ID from the provided URL.")

    token = decrypt_token(current_user.shortcut_api_token)
    try:
        story = await fetch_shortcut_story(story_id, token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return ShortcutPreviewOut(
        story_id=story["story_id"],
        name=story["name"],
        description=story["description"],
        story_type=story["story_type"],
        app_url=story["app_url"],
    )


# ── Task list & create ─────────────────────────────────────────────────────────

@router.get("/projects/{project_id}/tasks/", response_model=list[TaskOut])
async def list_tasks(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _assert_member(project_id, current_user.id, session)

    result = await session.execute(
        select(Task)
        .options(selectinload(Task.analysis))
        .where(Task.project_id == project_id)
        .order_by(Task.created_at.desc())
    )
    tasks = result.scalars().all()
    return [_task_to_out(t) for t in tasks]


@router.post("/projects/{project_id}/tasks/", status_code=202)
async def create_task(
    project_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
    title: str = Form(...),
    description: str = Form(...),
    jira_id: Optional[str] = Form(default=None),
    shortcut_story_id: Optional[str] = Form(default=None),
    shortcut_story_url: Optional[str] = Form(default=None),
    attachment: Optional[UploadFile] = File(default=None),
):
    await _assert_member(project_id, current_user.id, session)

    if not current_user.github_connected:
        raise HTTPException(status_code=400, detail="GitHub must be connected to use the Dev Assistant.")

    attachment_path = None
    if attachment and attachment.filename:
        dest = MEDIA_DIR / f"{uuid.uuid4()}_{attachment.filename}"
        with dest.open("wb") as f:
            shutil.copyfileobj(attachment.file, f)
        attachment_path = str(dest)

    task = Task(
        project_id=project_id,
        created_by_id=current_user.id,
        title=title,
        description=description,
        jira_id=jira_id,
        shortcut_story_id=shortcut_story_id,
        shortcut_story_url=shortcut_story_url,
        attachment=attachment_path,
        status=Task.STATUS_PENDING,
    )
    session.add(task)
    await session.commit()
    await session.refresh(task)

    encrypted_token = current_user.github_access_token

    async def run_analysis():
        await analyse_task(task.id, encrypted_token, async_session_maker)

    background_tasks.add_task(run_analysis)

    return {
        "id": str(task.id),
        "project": str(project_id),
        "title": task.title,
        "description": task.description,
        "status": task.status,
        "error_message": task.error_message,
        "created_by_id": str(task.created_by_id),
        "analysis": None,
        "created_at": task.created_at.isoformat(),
        "updated_at": task.updated_at.isoformat(),
    }


# ── Task detail ────────────────────────────────────────────────────────────────

@router.get("/projects/{project_id}/tasks/{task_id}/", response_model=TaskDetailOut)
async def get_task(
    project_id: uuid.UUID,
    task_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _assert_member(project_id, current_user.id, session)

    result = await session.execute(
        select(Task)
        .options(selectinload(Task.analysis).selectinload(TaskAnalysis.answers))
        .where(and_(Task.id == task_id, Task.project_id == project_id))
    )
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Not found.")

    return TaskDetailOut(
        id=task.id,
        title=task.title,
        description=task.description,
        jira_id=task.jira_id,
        shortcut_story_id=task.shortcut_story_id,
        shortcut_story_url=task.shortcut_story_url,
        attachment=task.attachment,
        status=task.status,
        error_message=task.error_message,
        created_by_id=task.created_by_id,
        created_at=task.created_at,
        updated_at=task.updated_at,
        analysis=_analysis_to_out(task.analysis) if task.analysis else None,
    )


@router.delete("/projects/{project_id}/tasks/{task_id}/", status_code=204)
async def delete_task(
    project_id: uuid.UUID,
    task_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _assert_member(project_id, current_user.id, session)
    task = await _get_task_or_404(task_id, project_id, session)

    if task.created_by_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the task creator can delete this task.")

    await session.delete(task)
    await session.commit()


# ── Status & regenerate ────────────────────────────────────────────────────────

@router.get("/projects/{project_id}/tasks/{task_id}/status/", response_model=TaskStatusOut)
async def task_status(
    project_id: uuid.UUID,
    task_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _assert_member(project_id, current_user.id, session)
    task = await _get_task_or_404(task_id, project_id, session)
    return TaskStatusOut(task_id=task.id, status=task.status, error_message=task.error_message)


@router.post("/projects/{project_id}/tasks/{task_id}/regenerate/", status_code=202)
async def regenerate_task(
    project_id: uuid.UUID,
    task_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _assert_member(project_id, current_user.id, session)
    task = await _get_task_or_404(task_id, project_id, session)

    if not current_user.github_connected:
        raise HTTPException(status_code=400, detail="GitHub must be connected to run analysis.")

    task.status = Task.STATUS_PENDING
    task.error_message = None
    await session.commit()

    encrypted_token = current_user.github_access_token

    async def run_analysis():
        await analyse_task(task.id, encrypted_token, async_session_maker)

    background_tasks.add_task(run_analysis)
    return {"message": "Analysis re-triggered.", "task_id": str(task_id)}


# ── Product answers ────────────────────────────────────────────────────────────

@router.post("/projects/{project_id}/tasks/{task_id}/answers/")
async def save_answers(
    project_id: uuid.UUID,
    task_id: uuid.UUID,
    body: SaveAnswersIn,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _assert_member(project_id, current_user.id, session)
    task = await _get_task_or_404(task_id, project_id, session)

    result = await session.execute(
        select(TaskAnalysis).where(TaskAnalysis.task_id == task.id)
    )
    analysis = result.scalar_one_or_none()
    if not analysis:
        raise HTTPException(status_code=400, detail="No analysis found for this task.")

    # Delete existing answers
    existing = await session.execute(
        select(ProductAnswer).where(ProductAnswer.analysis_id == analysis.id)
    )
    for answer in existing.scalars().all():
        await session.delete(answer)

    for item in body.answers:
        answer = ProductAnswer(
            analysis_id=analysis.id,
            question=item.question,
            answer=item.answer,
            answered_by_id=current_user.id,
            answered_at=_now(),
        )
        session.add(answer)

    await session.commit()
    return {"message": f"{len(body.answers)} answer(s) saved.", "task_id": str(task_id)}
