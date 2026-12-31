import hashlib
import hmac
import uuid
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.crypto import decrypt_token, encrypt_token
from app.database import get_async_session
from app.deps import current_active_user
from app.models.user import User

router = APIRouter(prefix="/me/github", tags=["github"])

GITHUB_API = "https://api.github.com"


def _make_state(user_id: uuid.UUID) -> str:
    return hmac.new(
        settings.secret_key.encode(), str(user_id).encode(), hashlib.sha256
    ).hexdigest()


def _verify_state(user_id: uuid.UUID, state: str) -> bool:
    expected = _make_state(user_id)
    return hmac.compare_digest(expected, state)


def _gh_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


@router.post("/authorize")
async def github_authorize(
    current_user: Annotated[User, Depends(current_active_user)],
):
    state = _make_state(current_user.id)
    params = {
        "client_id": settings.github_client_id,
        "redirect_uri": settings.github_redirect_uri,
        "scope": "read:user repo read:org",
        "state": state,
    }
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return {"auth_url": f"https://github.com/login/oauth/authorize?{query}"}


@router.get("/callback")
async def github_callback(
    code: str,
    state: str,
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    if not _verify_state(current_user.id, state):
        raise HTTPException(status_code=400, detail="Invalid state parameter.")

    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            "https://github.com/login/oauth/access_token",
            json={
                "client_id": settings.github_client_id,
                "client_secret": settings.github_client_secret,
                "code": code,
                "redirect_uri": settings.github_redirect_uri,
            },
            headers={"Accept": "application/json"},
        )

    if resp.status_code != 200:
        raise HTTPException(status_code=400, detail="Failed to exchange code for token.")

    data = resp.json()
    access_token = data.get("access_token")
    if not access_token:
        raise HTTPException(status_code=400, detail=data.get("error_description", "No access token returned."))

    current_user.github_access_token = encrypt_token(access_token)
    session.add(current_user)
    await session.commit()

    return {"message": "GitHub connected successfully.", "github_connected": True}


@router.delete("/disconnect")
async def github_disconnect(
    current_user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_async_session)],
):
    current_user.github_access_token = None
    session.add(current_user)
    await session.commit()
    return {"message": "GitHub disconnected successfully."}


@router.get("/profile")
async def github_profile(
    current_user: Annotated[User, Depends(current_active_user)],
):
    if not current_user.github_connected:
        raise HTTPException(status_code=400, detail="GitHub is not connected.")

    token = decrypt_token(current_user.github_access_token)
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(f"{GITHUB_API}/user", headers=_gh_headers(token))

    if resp.status_code != 200:
        raise HTTPException(status_code=400, detail="Failed to fetch GitHub profile.")

    data = resp.json()
    return {
        "github_username": data.get("login"),
        "name": data.get("name"),
        "avatar_url": data.get("avatar_url"),
        "bio": data.get("bio"),
        "public_repos": data.get("public_repos", 0),
        "followers": data.get("followers", 0),
        "following": data.get("following", 0),
        "github_url": data.get("html_url"),
    }


@router.get("/repos")
async def github_repos(
    current_user: Annotated[User, Depends(current_active_user)],
    type: str = Query(default="owner"),
    sort: str = Query(default="updated"),
    per_page: int = Query(default=30, ge=1, le=100),
    page: int = Query(default=1, ge=1),
):
    if not current_user.github_connected:
        raise HTTPException(status_code=400, detail="GitHub is not connected.")

    token = decrypt_token(current_user.github_access_token)
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            f"{GITHUB_API}/user/repos",
            headers=_gh_headers(token),
            params={"type": type, "sort": sort, "per_page": per_page, "page": page},
        )

    if resp.status_code != 200:
        raise HTTPException(status_code=400, detail="Failed to fetch repositories.")

    repos = []
    for r in resp.json():
        repos.append({
            "id": r["id"],
            "name": r["name"],
            "full_name": r["full_name"],
            "description": r.get("description"),
            "private": r.get("private", False),
            "html_url": r.get("html_url"),
            "clone_url": r.get("clone_url"),
            "ssh_url": r.get("ssh_url"),
            "default_branch": r.get("default_branch"),
            "language": r.get("language"),
            "stars": r.get("stargazers_count", 0),
            "forks": r.get("forks_count", 0),
            "open_issues": r.get("open_issues_count", 0),
            "updated_at": r.get("updated_at"),
            "created_at": r.get("created_at"),
        })

    return {"count": len(repos), "repos": repos}


@router.get("/repos/{owner}/{repo}")
async def github_repo_detail(
    owner: str,
    repo: str,
    current_user: Annotated[User, Depends(current_active_user)],
):
    if not current_user.github_connected:
        raise HTTPException(status_code=400, detail="GitHub is not connected.")

    token = decrypt_token(current_user.github_access_token)
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(f"{GITHUB_API}/repos/{owner}/{repo}", headers=_gh_headers(token))

    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail="Repository not found.")
    if resp.status_code != 200:
        raise HTTPException(status_code=400, detail="Failed to fetch repository.")

    r = resp.json()
    return {
        "id": r["id"],
        "name": r["name"],
        "full_name": r["full_name"],
        "description": r.get("description"),
        "private": r.get("private", False),
        "html_url": r.get("html_url"),
        "clone_url": r.get("clone_url"),
        "ssh_url": r.get("ssh_url"),
        "default_branch": r.get("default_branch"),
        "language": r.get("language"),
        "stars": r.get("stargazers_count", 0),
        "forks": r.get("forks_count", 0),
        "open_issues": r.get("open_issues_count", 0),
        "topics": r.get("topics", []),
        "homepage": r.get("homepage"),
        "updated_at": r.get("updated_at"),
        "created_at": r.get("created_at"),
        "pushed_at": r.get("pushed_at"),
        "owner": {
            "username": r["owner"]["login"],
            "avatar_url": r["owner"]["avatar_url"],
        },
    }


@router.get("/orgs")
async def github_orgs(
    current_user: Annotated[User, Depends(current_active_user)],
):
    if not current_user.github_connected:
        raise HTTPException(status_code=400, detail="GitHub is not connected.")

    token = decrypt_token(current_user.github_access_token)
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(f"{GITHUB_API}/user/orgs", headers=_gh_headers(token))

    if resp.status_code != 200:
        raise HTTPException(status_code=400, detail="Failed to fetch organisations.")

    orgs = [
        {
            "id": o["id"],
            "login": o["login"],
            "description": o.get("description"),
            "avatar_url": o.get("avatar_url"),
            "url": o.get("url"),
        }
        for o in resp.json()
    ]
    return {"count": len(orgs), "organisations": orgs}
