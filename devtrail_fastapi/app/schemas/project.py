import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel

from app.models.project import ROLES


class ProjectCreate(BaseModel):
    name: str
    description: Optional[str] = None


class ProjectUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None


class ProjectOut(BaseModel):
    id: uuid.UUID
    name: str
    description: Optional[str]
    is_active: bool
    created_at: datetime
    member_count: Optional[int] = None

    model_config = {"from_attributes": True}


class MemberOut(BaseModel):
    id: int
    user_id: uuid.UUID
    email: str
    full_name: str
    role: str
    is_active: bool
    joined_at: datetime
    deactivated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class AddMemberIn(BaseModel):
    email: str
    role: str

    def validate_role(self) -> None:
        if self.role not in ROLES:
            raise ValueError(f"Role must be one of: {', '.join(ROLES)}")


class UpdateRoleIn(BaseModel):
    role: str

    def validate_role(self) -> None:
        if self.role not in ROLES:
            raise ValueError(f"Role must be one of: {', '.join(ROLES)}")


class SelfEnrollIn(BaseModel):
    project_id: uuid.UUID
    role: str


class MembershipOut(BaseModel):
    project_id: uuid.UUID
    name: str
    description: Optional[str]
    role: str
    joined_at: datetime

    model_config = {"from_attributes": True}


class RoleOut(BaseModel):
    value: str
    label: str
    description: str


class TabOut(BaseModel):
    key: str
    label: str


class TabsOut(BaseModel):
    project_id: Optional[uuid.UUID] = None
    role: Optional[str] = None
    tabs: list[TabOut]


class RosterOut(BaseModel):
    total_active: int
    total_inactive: int
    members: list[MemberOut]
