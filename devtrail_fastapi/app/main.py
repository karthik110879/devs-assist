import uuid
from contextlib import asynccontextmanager
from typing import Annotated, Optional

from fastapi import Depends, FastAPI
from fastapi_users import schemas

from app.database import create_all_tables
from app.deps import auth_backend, current_active_user, fastapi_users
from app.models.user import User
from app.routers.github import router as github_router
from app.routers.shortcut import router as shortcut_router
from app.routers.projects import router as projects_router
from app.routers.tasks import router as tasks_router
from app.routers.support import router as support_router
from app.routers.features import router as features_router
from app.routers.invitations import router as invitations_router


# ── fastapi-users schemas ──────────────────────────────────────────────────────

class UserRead(schemas.BaseUser[uuid.UUID]):
    first_name: str
    last_name: str
    phone: Optional[str] = None
    employee_number: Optional[str] = None
    github_connected: bool = False
    shortcut_connected: bool = False


class UserCreate(schemas.BaseUserCreate):
    first_name: str
    last_name: str
    phone: Optional[str] = None


class UserUpdate(schemas.BaseUserUpdate):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    phone: Optional[str] = None
    employee_number: Optional[str] = None


# ── App lifecycle ──────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    await create_all_tables()
    yield


app = FastAPI(
    title="DevTrail API",
    version="1.0.0",
    description="Backend API for DevTrail — project management and AI-powered story analysis.",
    lifespan=lifespan,
)


# ── fastapi-users routers ──────────────────────────────────────────────────────

app.include_router(
    fastapi_users.get_auth_router(auth_backend),
    prefix="/api/auth/jwt",
    tags=["auth"],
)
app.include_router(
    fastapi_users.get_register_router(UserRead, UserCreate),
    prefix="/api/auth",
    tags=["auth"],
)
app.include_router(
    fastapi_users.get_verify_router(UserRead),
    prefix="/api/auth",
    tags=["auth"],
)
app.include_router(
    fastapi_users.get_reset_password_router(),
    prefix="/api/auth",
    tags=["auth"],
)
app.include_router(
    fastapi_users.get_users_router(UserRead, UserUpdate),
    prefix="/api/users",
    tags=["users"],
)


# ── Custom routers ─────────────────────────────────────────────────────────────

app.include_router(github_router, prefix="/api")
app.include_router(shortcut_router, prefix="/api")
app.include_router(projects_router, prefix="/api")
app.include_router(tasks_router, prefix="/api")
app.include_router(support_router, prefix="/api")
app.include_router(features_router, prefix="/api")
app.include_router(invitations_router, prefix="/api")


# ── Profile endpoint ───────────────────────────────────────────────────────────

@app.get("/api/me", response_model=UserRead, tags=["profile"])
async def get_me(current_user: Annotated[User, Depends(current_active_user)]):
    return UserRead(
        id=current_user.id,
        email=current_user.email,
        is_active=current_user.is_active,
        is_superuser=current_user.is_superuser,
        is_verified=current_user.is_verified,
        first_name=current_user.first_name,
        last_name=current_user.last_name,
        phone=current_user.phone,
        employee_number=current_user.employee_number,
        github_connected=current_user.github_connected,
        shortcut_connected=current_user.shortcut_connected,
    )


@app.get("/health", tags=["health"])
async def health():
    return {"status": "ok"}
