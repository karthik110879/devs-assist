import uuid
from datetime import datetime
from typing import Optional
from pydantic import BaseModel


class TestCaseIn(BaseModel):
    title: str
    description: str = ""
    steps: list[str] = []
    expected_result: str = ""


class TestCaseOut(BaseModel):
    id: uuid.UUID
    title: str
    description: str
    steps: list[str]
    expected_result: str
    status: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class FeatureIn(BaseModel):
    name: str
    summary: str = ""
    order: int = 0


class FeaturePatch(BaseModel):
    name: Optional[str] = None
    summary: Optional[str] = None
    order: Optional[int] = None


class FeatureListOut(BaseModel):
    id: uuid.UUID
    name: str
    summary: str
    order: int
    test_case_count: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class FeatureOut(BaseModel):
    id: uuid.UUID
    name: str
    summary: str
    order: int
    test_cases: list[TestCaseOut]
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class FeatureGroupIn(BaseModel):
    name: str
    description: str = ""
    order: int = 0


class FeatureGroupPatch(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    order: Optional[int] = None


class FeatureGroupOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str
    order: int
    feature_count: int
    features: list[FeatureListOut]
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ClassificationReviewOut(BaseModel):
    id: uuid.UUID
    task_id: uuid.UUID
    task_title: Optional[str] = None
    proposed_group_name: str
    proposed_feature_name: str
    proposed_summary_update: str
    proposed_test_cases: list[dict]
    is_new_group: bool
    is_new_feature: bool
    ai_confidence: str
    status: str
    resolved_feature_id: Optional[uuid.UUID] = None
    reviewed_at: Optional[datetime] = None
    rejection_reason: str
    created_at: datetime

    model_config = {"from_attributes": True}


class ApproveClassificationIn(BaseModel):
    group_name: str
    feature_name: str
    summary_update: str = ""
    test_cases: list[TestCaseIn] = []


class RejectClassificationIn(BaseModel):
    reason: str = ""
