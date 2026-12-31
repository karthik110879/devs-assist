import hashlib
import hmac
import uuid
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.crypto import encrypt_token
from app.database import get_async_session
from app.deps import current_active_user
from app.models.user import User

router = APIRouter(prefix="/me/shortcut", tags=["shortcut"])


def _make_state(user_id: uuid.UUID) -> str:
    return hmac.new(
        settings.secret_key.encode(), f"shortcut:{user_id}".encode(), hashlib.sha256
    ).hexdigest()


def _verify_state(user_id: uuid.UUID, state: str) -> bool:
    return hmac.compare_digest(_make_state(user_id), state)


@router.post("/authorize")
async def shortcut_authorize(
    current_user: Annotated[User, Depends(current_active_user)],
):
    state = _make_state(current_user.id)
    params = {
        "client_id": settings.shortcut_client_id,
        "redirect_uri": settings.shortcut_redirect_uri,
        "response_type": "code",
        "state": state,
    }
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return {"auth_url": f"https://app.shortcut.com/oauth/authorize?{query}"}


@router.get("/callback")
async def shortcut_callback(
    code: str,
    state: str,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    if not _verify_state(current_user.id, state):
        raise HTTPException(status_code=400, detail="Invalid state parameter.")

    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            "https://app.shortcut.com/oauth/token",
            json={
                "client_id": settings.shortcut_client_id,
                "client_secret": settings.shortcut_client_secret,
                "code": code,
                "redirect_uri": settings.shortcut_redirect_uri,
                "grant_type": "authorization_code",
            },
            headers={"Accept": "application/json"},
        )

    if resp.status_code != 200:
        raise HTTPException(status_code=400, detail="Failed to exchange code for token.")

    data = resp.json()
    access_token = data.get("access_token")
    if not access_token:
        raise HTTPException(status_code=400, detail="No access token returned from Shortcut.")

    current_user.shortcut_api_token = encrypt_token(access_token)
    session.add(current_user)
    await session.commit()

    return {"message": "Shortcut connected successfully.", "shortcut_connected": True}


@router.delete("/disconnect")
async def shortcut_disconnect(
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    current_user.shortcut_api_token = None
    session.add(current_user)
    await session.commit()
    return {"message": "Shortcut disconnected."}
