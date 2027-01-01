import uuid
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_async_session
from app.deps import current_active_user
from app.models.feature import Feature, FeatureClassificationReview, FeatureGroup, FeatureTestCase
from app.models.project import Project, ProjectMember
from app.models.task import Task
from app.models.user import User
from app.schemas.feature import (
    ApproveClassificationIn,
    ClassificationReviewOut,
    FeatureGroupIn,
    FeatureGroupOut,
    FeatureGroupPatch,
    FeatureIn,
    FeatureListOut,
    FeatureOut,
    FeaturePatch,
    RejectClassificationIn,
    TestCaseIn,
    TestCaseOut,
)

router = APIRouter(tags=["features"])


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


async def _get_project_or_404(project_id: uuid.UUID, session: AsyncSession) -> Project:
    result = await session.execute(select(Project).where(and_(Project.id == project_id, Project.is_active == True)))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")
    return project


async def _get_group_or_404(group_id: uuid.UUID, project_id: uuid.UUID, session: AsyncSession) -> FeatureGroup:
    result = await session.execute(
        select(FeatureGroup).where(and_(FeatureGroup.id == group_id, FeatureGroup.project_id == project_id))
    )
    group = result.scalar_one_or_none()
    if not group:
        raise HTTPException(status_code=404, detail="Feature group not found.")
    return group


async def _get_feature_or_404(feature_id: uuid.UUID, group_id: uuid.UUID, session: AsyncSession) -> Feature:
    result = await session.execute(
        select(Feature).where(and_(Feature.id == feature_id, Feature.group_id == group_id))
    )
    feature = result.scalar_one_or_none()
    if not feature:
        raise HTTPException(status_code=404, detail="Feature not found.")
    return feature


# ── Feature Groups ─────────────────────────────────────────────────────────────

@router.get("/projects/{project_id}/features", response_model=list[FeatureGroupOut])
async def list_feature_groups(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_project_or_404(project_id, session)
    await _assert_member(project_id, current_user.id, session)

    result = await session.execute(
        select(FeatureGroup)
        .where(FeatureGroup.project_id == project_id)
        .options(selectinload(FeatureGroup.features).selectinload(Feature.test_cases))
        .order_by(FeatureGroup.order, FeatureGroup.name)
    )
    groups = result.scalars().all()

    out = []
    for g in groups:
        features_out = [
            FeatureListOut(
                id=f.id,
                name=f.name,
                summary=f.summary,
                order=f.order,
                test_case_count=len(f.test_cases),
                created_at=f.created_at,
                updated_at=f.updated_at,
            )
            for f in g.features
        ]
        out.append(FeatureGroupOut(
            id=g.id,
            name=g.name,
            description=g.description,
            order=g.order,
            feature_count=len(g.features),
            features=features_out,
            created_at=g.created_at,
            updated_at=g.updated_at,
        ))
    return out


@router.post("/projects/{project_id}/features", response_model=FeatureGroupOut, status_code=201)
async def create_feature_group(
    project_id: uuid.UUID,
    body: FeatureGroupIn,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_project_or_404(project_id, session)
    await _assert_member(project_id, current_user.id, session)

    group = FeatureGroup(
        project_id=project_id,
        created_by_id=current_user.id,
        name=body.name,
        description=body.description,
        order=body.order,
    )
    session.add(group)
    await session.commit()
    await session.refresh(group)

    return FeatureGroupOut(
        id=group.id, name=group.name, description=group.description,
        order=group.order, feature_count=0, features=[],
        created_at=group.created_at, updated_at=group.updated_at,
    )


@router.patch("/projects/{project_id}/features/{group_id}", response_model=FeatureGroupOut)
async def update_feature_group(
    project_id: uuid.UUID,
    group_id: uuid.UUID,
    body: FeatureGroupPatch,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_project_or_404(project_id, session)
    await _assert_member(project_id, current_user.id, session)
    group = await _get_group_or_404(group_id, project_id, session)

    if body.name is not None:
        group.name = body.name
    if body.description is not None:
        group.description = body.description
    if body.order is not None:
        group.order = body.order
    group.updated_at = _now()
    await session.commit()

    result = await session.execute(
        select(FeatureGroup)
        .where(FeatureGroup.id == group_id)
        .options(selectinload(FeatureGroup.features).selectinload(Feature.test_cases))
    )
    group = result.scalar_one()
    features_out = [
        FeatureListOut(id=f.id, name=f.name, summary=f.summary, order=f.order,
                       test_case_count=len(f.test_cases), created_at=f.created_at, updated_at=f.updated_at)
        for f in group.features
    ]
    return FeatureGroupOut(id=group.id, name=group.name, description=group.description,
                           order=group.order, feature_count=len(group.features), features=features_out,
                           created_at=group.created_at, updated_at=group.updated_at)


@router.delete("/projects/{project_id}/features/{group_id}", status_code=204)
async def delete_feature_group(
    project_id: uuid.UUID,
    group_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_project_or_404(project_id, session)
    await _assert_member(project_id, current_user.id, session)
    group = await _get_group_or_404(group_id, project_id, session)
    await session.delete(group)
    await session.commit()


# ── Features ───────────────────────────────────────────────────────────────────

@router.get("/projects/{project_id}/features/{group_id}/items", response_model=list[FeatureOut])
async def list_features(
    project_id: uuid.UUID,
    group_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_project_or_404(project_id, session)
    await _assert_member(project_id, current_user.id, session)
    await _get_group_or_404(group_id, project_id, session)

    result = await session.execute(
        select(Feature)
        .where(Feature.group_id == group_id)
        .options(selectinload(Feature.test_cases))
        .order_by(Feature.order, Feature.name)
    )
    features = result.scalars().all()
    return [
        FeatureOut(
            id=f.id, name=f.name, summary=f.summary, order=f.order,
            test_cases=[TestCaseOut.model_validate(tc) for tc in f.test_cases],
            created_at=f.created_at, updated_at=f.updated_at,
        )
        for f in features
    ]


@router.post("/projects/{project_id}/features/{group_id}/items", response_model=FeatureOut, status_code=201)
async def create_feature(
    project_id: uuid.UUID,
    group_id: uuid.UUID,
    body: FeatureIn,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_project_or_404(project_id, session)
    await _assert_member(project_id, current_user.id, session)
    await _get_group_or_404(group_id, project_id, session)

    feature = Feature(group_id=group_id, name=body.name, summary=body.summary, order=body.order)
    session.add(feature)
    await session.commit()
    await session.refresh(feature)

    return FeatureOut(id=feature.id, name=feature.name, summary=feature.summary,
                      order=feature.order, test_cases=[],
                      created_at=feature.created_at, updated_at=feature.updated_at)


@router.get("/projects/{project_id}/features/{group_id}/items/{feature_id}", response_model=FeatureOut)
async def get_feature(
    project_id: uuid.UUID,
    group_id: uuid.UUID,
    feature_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_project_or_404(project_id, session)
    await _assert_member(project_id, current_user.id, session)
    await _get_group_or_404(group_id, project_id, session)

    result = await session.execute(
        select(Feature)
        .where(and_(Feature.id == feature_id, Feature.group_id == group_id))
        .options(selectinload(Feature.test_cases))
    )
    feature = result.scalar_one_or_none()
    if not feature:
        raise HTTPException(status_code=404, detail="Feature not found.")

    return FeatureOut(
        id=feature.id, name=feature.name, summary=feature.summary, order=feature.order,
        test_cases=[TestCaseOut.model_validate(tc) for tc in feature.test_cases],
        created_at=feature.created_at, updated_at=feature.updated_at,
    )


@router.patch("/projects/{project_id}/features/{group_id}/items/{feature_id}", response_model=FeatureOut)
async def update_feature(
    project_id: uuid.UUID,
    group_id: uuid.UUID,
    feature_id: uuid.UUID,
    body: FeaturePatch,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_project_or_404(project_id, session)
    await _assert_member(project_id, current_user.id, session)
    await _get_group_or_404(group_id, project_id, session)

    result = await session.execute(
        select(Feature)
        .where(and_(Feature.id == feature_id, Feature.group_id == group_id))
        .options(selectinload(Feature.test_cases))
    )
    feature = result.scalar_one_or_none()
    if not feature:
        raise HTTPException(status_code=404, detail="Feature not found.")

    if body.name is not None:
        feature.name = body.name
    if body.summary is not None:
        feature.summary = body.summary
    if body.order is not None:
        feature.order = body.order
    feature.updated_at = _now()
    await session.commit()
    await session.refresh(feature)

    return FeatureOut(
        id=feature.id, name=feature.name, summary=feature.summary, order=feature.order,
        test_cases=[TestCaseOut.model_validate(tc) for tc in feature.test_cases],
        created_at=feature.created_at, updated_at=feature.updated_at,
    )


@router.delete("/projects/{project_id}/features/{group_id}/items/{feature_id}", status_code=204)
async def delete_feature(
    project_id: uuid.UUID,
    group_id: uuid.UUID,
    feature_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_project_or_404(project_id, session)
    await _assert_member(project_id, current_user.id, session)
    feature = await _get_feature_or_404(feature_id, group_id, session)
    await session.delete(feature)
    await session.commit()


# ── Test Cases ─────────────────────────────────────────────────────────────────

@router.post("/projects/{project_id}/features/{group_id}/items/{feature_id}/test-cases", response_model=TestCaseOut, status_code=201)
async def add_test_case(
    project_id: uuid.UUID,
    group_id: uuid.UUID,
    feature_id: uuid.UUID,
    body: TestCaseIn,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_project_or_404(project_id, session)
    await _assert_member(project_id, current_user.id, session)
    feature = await _get_feature_or_404(feature_id, group_id, session)

    tc = FeatureTestCase(
        feature_id=feature.id,
        title=body.title,
        description=body.description,
        steps=body.steps,
        expected_result=body.expected_result,
    )
    session.add(tc)
    await session.commit()
    await session.refresh(tc)
    return TestCaseOut.model_validate(tc)


# ── Classification Review Queue ────────────────────────────────────────────────

@router.get("/projects/{project_id}/feature-reviews", response_model=list[ClassificationReviewOut])
async def list_pending_reviews(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_project_or_404(project_id, session)
    await _assert_member(project_id, current_user.id, session)

    result = await session.execute(
        select(FeatureClassificationReview)
        .join(Task, FeatureClassificationReview.task_id == Task.id)
        .where(and_(Task.project_id == project_id, FeatureClassificationReview.status == "pending"))
        .options(selectinload(FeatureClassificationReview.resolved_feature))
        .order_by(FeatureClassificationReview.created_at.desc())
    )
    reviews = result.scalars().all()

    out = []
    for r in reviews:
        task_result = await session.execute(select(Task).where(Task.id == r.task_id))
        task = task_result.scalar_one_or_none()
        out.append(ClassificationReviewOut(
            id=r.id,
            task_id=r.task_id,
            task_title=task.title if task else None,
            proposed_group_name=r.proposed_group_name,
            proposed_feature_name=r.proposed_feature_name,
            proposed_summary_update=r.proposed_summary_update,
            proposed_test_cases=r.proposed_test_cases,
            is_new_group=r.is_new_group,
            is_new_feature=r.is_new_feature,
            ai_confidence=r.ai_confidence,
            status=r.status,
            resolved_feature_id=r.resolved_feature_id,
            reviewed_at=r.reviewed_at,
            rejection_reason=r.rejection_reason,
            created_at=r.created_at,
        ))
    return out


@router.post("/projects/{project_id}/feature-reviews/{review_id}/approve")
async def approve_classification(
    project_id: uuid.UUID,
    review_id: uuid.UUID,
    body: ApproveClassificationIn,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_project_or_404(project_id, session)
    await _assert_member(project_id, current_user.id, session)

    result = await session.execute(
        select(FeatureClassificationReview)
        .join(Task, FeatureClassificationReview.task_id == Task.id)
        .where(and_(
            FeatureClassificationReview.id == review_id,
            Task.project_id == project_id,
            FeatureClassificationReview.status == "pending",
        ))
    )
    review = result.scalar_one_or_none()
    if not review:
        raise HTTPException(status_code=404, detail="Pending review not found.")

    # Get or create feature group
    group_result = await session.execute(
        select(FeatureGroup).where(and_(FeatureGroup.project_id == project_id, FeatureGroup.name == body.group_name))
    )
    group = group_result.scalar_one_or_none()
    if not group:
        group = FeatureGroup(project_id=project_id, created_by_id=current_user.id, name=body.group_name)
        session.add(group)
        await session.flush()

    # Get or create feature
    feature_result = await session.execute(
        select(Feature).where(and_(Feature.group_id == group.id, Feature.name == body.feature_name))
    )
    feature = feature_result.scalar_one_or_none()
    is_new = feature is None
    if not feature:
        feature = Feature(group_id=group.id, name=body.feature_name)
        session.add(feature)
        await session.flush()

    # Update summary
    if body.summary_update:
        if is_new or not feature.summary:
            feature.summary = body.summary_update
        else:
            feature.summary = feature.summary + "\n\n" + body.summary_update
        feature.updated_at = _now()

    # Add test cases
    for tc_data in body.test_cases:
        tc = FeatureTestCase(
            feature_id=feature.id,
            title=tc_data.title,
            description=tc_data.description,
            steps=tc_data.steps,
            expected_result=tc_data.expected_result,
        )
        session.add(tc)

    # Mark approved
    review.status = "approved"
    review.resolved_feature_id = feature.id
    review.reviewed_by_id = current_user.id
    review.reviewed_at = _now()
    review.updated_at = _now()

    await session.commit()
    return {
        "message": f'Classification approved. Feature "{feature.name}" updated.',
        "feature_id": str(feature.id),
        "group_id": str(group.id),
    }


@router.post("/projects/{project_id}/feature-reviews/{review_id}/reject")
async def reject_classification(
    project_id: uuid.UUID,
    review_id: uuid.UUID,
    body: RejectClassificationIn,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    await _get_project_or_404(project_id, session)
    await _assert_member(project_id, current_user.id, session)

    result = await session.execute(
        select(FeatureClassificationReview)
        .join(Task, FeatureClassificationReview.task_id == Task.id)
        .where(and_(
            FeatureClassificationReview.id == review_id,
            Task.project_id == project_id,
            FeatureClassificationReview.status == "pending",
        ))
    )
    review = result.scalar_one_or_none()
    if not review:
        raise HTTPException(status_code=404, detail="Pending review not found.")

    review.status = "rejected"
    review.rejection_reason = body.reason
    review.reviewed_by_id = current_user.id
    review.reviewed_at = _now()
    review.updated_at = _now()
    await session.commit()
    return {"message": "Classification rejected."}
