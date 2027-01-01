import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, EmailStr


class SelfRegisterIn(BaseModel):
    first_name: str
    last_name: str
    email: EmailStr
    phone: Optional[str] = None
    app_base_url: str = "http://localhost:3000"


class ProjectInviteIn(BaseModel):
    first_name: str
    last_name: str
    email: EmailStr
    phone: Optional[str] = None
    role: str
    app_base_url: str = "http://localhost:3000"


class AcceptInviteIn(BaseModel):
    password: str


class InvitationOut(BaseModel):
    id: uuid.UUID
    token: uuid.UUID
    first_name: str
    last_name: str
    email: str
    phone: Optional[str]
    status: str
    project_id: Optional[uuid.UUID]
    project_role: Optional[str]
    email_sent_at: Optional[datetime]
    email_error: Optional[str]
    resend_count: int
    expires_at: datetime
    accepted_at: Optional[datetime]
    created_at: datetime

    model_config = {"from_attributes": True}


class InviteTokenPreviewOut(BaseModel):
    first_name: str
    last_name: str
    email: str
    is_project_invite: bool
    project_name: Optional[str] = None
