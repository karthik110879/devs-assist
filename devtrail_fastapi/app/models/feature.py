import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from app.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class FeatureGroup(Base):
    __tablename__ = "feature_groups"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_group_project_name"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    features: Mapped[list["Feature"]] = relationship("Feature", back_populates="group", lazy="select", order_by="Feature.order")


class Feature(Base):
    __tablename__ = "features"
    __table_args__ = (UniqueConstraint("group_id", "name", name="uq_feature_group_name"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    group_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("feature_groups.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    group: Mapped["FeatureGroup"] = relationship("FeatureGroup", back_populates="features")
    test_cases: Mapped[list["FeatureTestCase"]] = relationship("FeatureTestCase", back_populates="feature", lazy="select", order_by="FeatureTestCase.created_at")
    classifications: Mapped[list["FeatureClassificationReview"]] = relationship("FeatureClassificationReview", back_populates="resolved_feature", lazy="select")


class FeatureTestCase(Base):
    __tablename__ = "feature_test_cases"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    feature_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("features.id", ondelete="CASCADE"), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    steps: Mapped[list] = mapped_column(JSON, default=list)
    expected_result: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(10), default="pending", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    feature: Mapped["Feature"] = relationship("Feature", back_populates="test_cases")


class FeatureClassificationReview(Base):
    __tablename__ = "feature_classification_reviews"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, unique=True)
    proposed_group_name: Mapped[str] = mapped_column(String(200), nullable=False)
    proposed_feature_name: Mapped[str] = mapped_column(String(200), nullable=False)
    proposed_summary_update: Mapped[str] = mapped_column(Text, nullable=False, default="")
    proposed_test_cases: Mapped[list] = mapped_column(JSON, default=list)
    is_new_group: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_new_feature: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    ai_confidence: Mapped[str] = mapped_column(String(10), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(10), default="pending", nullable=False)
    resolved_feature_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("features.id", ondelete="SET NULL"), nullable=True)
    reviewed_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)

    resolved_feature: Mapped[Optional["Feature"]] = relationship("Feature", back_populates="classifications")
