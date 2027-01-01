"""
Async analysis service: identifies relevant GitHub repos, fetches code context,
then calls Claude to produce a structured story analysis.
"""
import base64
import json
import re
import uuid
from typing import Optional

import anthropic
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.config import settings
from app.crypto import decrypt_token

SHORTCUT_API = "https://api.app.shortcut.com/api/v3"
GITHUB_API = "https://api.github.com"
CLAUDE_MODEL = "claude-sonnet-4-6"

MAX_FILES_PER_REPO = 20
CODE_EXTENSIONS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rb", ".java",
    ".cs", ".php", ".rs", ".swift", ".kt", ".md", ".yaml", ".yml", ".json",
}


def _github_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


async def _fetch_user_repos(token: str) -> list[dict]:
    repos = []
    page = 1
    async with httpx.AsyncClient(timeout=10) as client:
        while page <= 5:
            resp = await client.get(
                f"{GITHUB_API}/user/repos",
                headers=_github_headers(token),
                params={"per_page": 100, "page": page, "sort": "updated"},
            )
            if resp.status_code != 200:
                break
            batch = resp.json()
            if not batch:
                break
            for r in batch:
                repos.append({
                    "full_name": r["full_name"],
                    "name": r["name"],
                    "description": r.get("description") or "",
                    "language": r.get("language") or "",
                    "private": r.get("private", False),
                })
            page += 1
    return repos


async def _identify_relevant_repos(
    client: anthropic.AsyncAnthropic, task_description: str, repos: list[dict]
) -> list[str]:
    if not repos:
        return []

    repo_list = "\n".join(
        f"- {r['full_name']} (language: {r['language'] or 'unknown'}, description: {r['description'] or 'none'})"
        for r in repos
    )

    prompt = f"""You are a senior software engineer helping identify which GitHub repositories are relevant to a development task.

Task description:
{task_description}

Available repositories:
{repo_list}

Identify which repositories need to be examined or modified to complete this task.
Return ONLY a JSON array of repository full names (owner/repo format).
Example: ["acme/api", "acme/web"]
If no repository is clearly relevant, return the single most likely one.
Return JSON only, no explanation."""

    message = await client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=500,
        messages=[{"role": "user", "content": prompt}],
    )
    text = message.content[0].text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    return json.loads(text)


async def _fetch_repo_default_branch(token: str, full_name: str) -> tuple[str, Optional[str]]:
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            f"{GITHUB_API}/repos/{full_name}",
            headers=_github_headers(token),
        )
    if resp.status_code == 403:
        return "", f"No read access to {full_name}"
    if resp.status_code == 404:
        return "", f"Repository {full_name} not found or is private"
    if resp.status_code != 200:
        return "", f"GitHub returned {resp.status_code} for {full_name}"
    return resp.json().get("default_branch", "main"), None


async def _fetch_repo_file_tree(token: str, full_name: str) -> tuple[list[dict], Optional[str]]:
    branch, err = await _fetch_repo_default_branch(token, full_name)
    if err:
        return [], err

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{GITHUB_API}/repos/{full_name}/git/trees/{branch}",
            headers=_github_headers(token),
            params={"recursive": "1"},
        )

    if resp.status_code == 403:
        return [], f"No read access to {full_name}"
    if resp.status_code == 404:
        return [], f"Repository {full_name} not found or branch '{branch}' does not exist"
    if resp.status_code != 200:
        return [], f"GitHub returned {resp.status_code} for {full_name}"

    tree = resp.json().get("tree", [])
    files = [{"path": item["path"], "type": item["type"]} for item in tree if item["type"] == "blob"]
    return files[:300], None


async def _fetch_file_content(token: str, full_name: str, path: str) -> Optional[str]:
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            f"{GITHUB_API}/repos/{full_name}/contents/{path}",
            headers=_github_headers(token),
        )
    if resp.status_code != 200:
        return None
    data = resp.json()
    if data.get("encoding") == "base64" and data.get("size", 0) < 50_000:
        try:
            return base64.b64decode(data["content"]).decode("utf-8", errors="replace")
        except Exception:
            return None
    return None


def _select_key_files(files: list[dict], task_description: str) -> list[str]:
    keywords = set(task_description.lower().split())
    scored = []
    for f in files:
        path = f["path"]
        ext = "." + path.rsplit(".", 1)[-1] if "." in path else ""
        if ext not in CODE_EXTENSIONS:
            continue
        score = sum(1 for kw in keywords if kw in path.lower())
        if "/" not in path:
            score += 2
        scored.append((score, path))
    scored.sort(key=lambda x: -x[0])
    return [path for _, path in scored[:MAX_FILES_PER_REPO]]


async def _build_code_context(token: str, full_name: str, files: list[dict], task_description: str) -> str:
    key_paths = _select_key_files(files, task_description)
    context_parts = [f"=== Repository: {full_name} ==="]
    context_parts.append("File tree (first 100 files):")
    context_parts.append("\n".join(f["path"] for f in files[:100]))
    context_parts.append("\nKey file contents:")

    for path in key_paths:
        content = await _fetch_file_content(token, full_name, path)
        if content:
            context_parts.append(f"\n--- {path} ---\n{content[:3000]}")

    return "\n".join(context_parts)


async def _run_story_analysis(
    client: anthropic.AsyncAnthropic,
    task_description: str,
    jira_id: Optional[str],
    code_context: str,
    inaccessible: list[str],
) -> dict:
    inaccessible_note = ""
    if inaccessible:
        inaccessible_note = f"\nNote: The following repositories could not be accessed due to permission errors: {', '.join(inaccessible)}\n"

    prompt = f"""You are a senior software engineer and technical analyst. Analyse this development story against the existing codebase and produce a structured plan.

Story{' (' + jira_id + ')' if jira_id else ''}:
{task_description}
{inaccessible_note}
Existing codebase context:
{code_context}

Return a JSON object with EXACTLY this structure:
{{
  "title": "Short title for this task (max 10 words)",
  "summary": "2-3 sentence AI summary of what needs to be implemented",
  "requirements": ["list of concrete technical requirements"],
  "acceptance_criteria": ["list of testable acceptance criteria"],
  "gaps": ["list of missing information or unanswered questions in the story"],
  "risks": ["list of technical risks, edge cases, or dependencies"],
  "product_questions": [
    {{"question": "question text", "context": "why this needs clarification"}}
  ]
}}

Be specific. Reference actual file names, function names, or patterns from the codebase where relevant.
Return JSON only, no markdown, no explanation."""

    message = await client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=4000,
        messages=[{"role": "user", "content": prompt}],
    )
    text = message.content[0].text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    return json.loads(text)


def parse_shortcut_story_id(url_or_id: str) -> Optional[str]:
    url_or_id = url_or_id.strip()
    if url_or_id.isdigit():
        return url_or_id
    match = re.search(r"/story/(\d+)", url_or_id)
    return match.group(1) if match else None


async def fetch_shortcut_story(story_id: str, token: str) -> dict:
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            f"{SHORTCUT_API}/stories/{story_id}",
            headers={"Shortcut-Token": token},
        )
    if resp.status_code == 401:
        raise ValueError("Shortcut API token is invalid or expired. Reconnect Shortcut from your profile.")
    if resp.status_code == 403:
        raise ValueError(f"You do not have access to Shortcut story {story_id}.")
    if resp.status_code == 404:
        raise ValueError(f"Shortcut story {story_id} was not found.")
    if resp.status_code != 200:
        raise ValueError(f"Shortcut returned an unexpected error (HTTP {resp.status_code}).")

    data = resp.json()
    return {
        "story_id": str(data.get("id", story_id)),
        "name": data.get("name", ""),
        "description": data.get("description", ""),
        "story_type": data.get("story_type", "feature"),
        "app_url": data.get("app_url", ""),
    }


async def _classify_task_into_feature(
    client: anthropic.AsyncAnthropic,
    analysis_result: dict,
    existing_groups: list[dict],
) -> dict:
    groups_context = "No existing feature groups yet."
    if existing_groups:
        groups_context = "Existing feature groups and features:\n"
        for g in existing_groups:
            groups_context += f"- Group: {g['group_name']}\n"
            for f in g["features"]:
                groups_context += f"  - Feature: {f}\n"

    prompt = f"""You are classifying a software development task into a feature group for documentation purposes.

Task title: {analysis_result.get('title', '')}
Task summary: {analysis_result.get('summary', '')}
Requirements: {json.dumps(analysis_result.get('requirements', []))}
Acceptance criteria: {json.dumps(analysis_result.get('acceptance_criteria', []))}

{groups_context}

Classify this task into the most appropriate feature group and feature name.
If it belongs to an existing group/feature, use those exact names.
If it is genuinely new and doesn't fit any existing group, propose a new group and feature name.

Also produce:
1. A concise summary update (2-3 sentences) describing what this task adds/changes to the feature.
2. Test cases derived from the acceptance criteria.

Return ONLY this JSON:
{{
  "group_name": "...",
  "feature_name": "...",
  "is_new_group": true,
  "is_new_feature": true,
  "confidence": "high/medium/low",
  "summary_update": "...",
  "test_cases": [
    {{
      "title": "...",
      "description": "...",
      "steps": ["step 1", "step 2"],
      "expected_result": "..."
    }}
  ]
}}"""

    message = await client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=2000,
        messages=[{"role": "user", "content": prompt}],
    )
    text = message.content[0].text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    return json.loads(text)


async def analyse_task(
    task_id: uuid.UUID,
    user_github_token_encrypted: str,
    session_factory: async_sessionmaker,
) -> None:
    from app.models.task import Task, TaskAnalysis

    async with session_factory() as session:
        result = await session.execute(select(Task).where(Task.id == task_id))
        task = result.scalar_one_or_none()
        if not task:
            return

        task.status = Task.STATUS_ANALYZING
        await session.commit()

    try:
        token = decrypt_token(user_github_token_encrypted)
        client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)

        all_repos = await _fetch_user_repos(token)
        if not all_repos:
            raise ValueError("No GitHub repositories found. Make sure your GitHub account has accessible repositories.")

        relevant_full_names = await _identify_relevant_repos(client, task.description, all_repos)

        code_context_parts = []
        inaccessible = []

        for full_name in relevant_full_names:
            files, error = await _fetch_repo_file_tree(token, full_name)
            if error:
                inaccessible.append(f"{full_name}: {error}")
                continue
            context = await _build_code_context(token, full_name, files, task.description)
            code_context_parts.append(context)

        code_context = "\n\n".join(code_context_parts) if code_context_parts else "No repository code could be accessed."

        ai_result = await _run_story_analysis(
            client, task.description, task.jira_id, code_context, inaccessible
        )

        async with session_factory() as session:
            result = await session.execute(select(Task).where(Task.id == task_id))
            task = result.scalar_one()

            existing = await session.execute(
                select(TaskAnalysis).where(TaskAnalysis.task_id == task_id)
            )
            analysis = existing.scalar_one_or_none()

            if analysis:
                analysis.identified_repos = relevant_full_names
                analysis.inaccessible_repos = inaccessible
                analysis.summary = ai_result.get("summary", "")
                analysis.requirements = ai_result.get("requirements", [])
                analysis.acceptance_criteria = ai_result.get("acceptance_criteria", [])
                analysis.gaps = ai_result.get("gaps", [])
                analysis.risks = ai_result.get("risks", [])
                analysis.product_questions = ai_result.get("product_questions", [])
            else:
                analysis = TaskAnalysis(
                    task_id=task_id,
                    identified_repos=relevant_full_names,
                    inaccessible_repos=inaccessible,
                    summary=ai_result.get("summary", ""),
                    requirements=ai_result.get("requirements", []),
                    acceptance_criteria=ai_result.get("acceptance_criteria", []),
                    gaps=ai_result.get("gaps", []),
                    risks=ai_result.get("risks", []),
                    product_questions=ai_result.get("product_questions", []),
                )
                session.add(analysis)

            if ai_result.get("title") and not task.title:
                task.title = ai_result["title"]

            task.status = Task.STATUS_COMPLETED
            task.error_message = None
            await session.commit()

        # Step 6: classify task into feature group (non-fatal)
        try:
            from app.models.feature import FeatureClassificationReview, FeatureGroup, Feature

            async with session_factory() as session:
                groups_result = await session.execute(
                    select(FeatureGroup)
                    .where(FeatureGroup.project_id == task.project_id)
                    .options(selectinload(FeatureGroup.features))
                )
                groups = groups_result.scalars().all()
                existing_groups = [
                    {"group_name": g.name, "features": [f.name for f in g.features]}
                    for g in groups
                ]

                classification = await _classify_task_into_feature(client, ai_result, existing_groups)

                existing_review = await session.execute(
                    select(FeatureClassificationReview).where(FeatureClassificationReview.task_id == task_id)
                )
                review = existing_review.scalar_one_or_none()
                if review:
                    review.proposed_group_name = classification.get("group_name", "")
                    review.proposed_feature_name = classification.get("feature_name", "")
                    review.proposed_summary_update = classification.get("summary_update", "")
                    review.proposed_test_cases = classification.get("test_cases", [])
                    review.is_new_group = classification.get("is_new_group", True)
                    review.is_new_feature = classification.get("is_new_feature", True)
                    review.ai_confidence = classification.get("confidence", "")
                    review.status = "pending"
                else:
                    review = FeatureClassificationReview(
                        task_id=task_id,
                        proposed_group_name=classification.get("group_name", ""),
                        proposed_feature_name=classification.get("feature_name", ""),
                        proposed_summary_update=classification.get("summary_update", ""),
                        proposed_test_cases=classification.get("test_cases", []),
                        is_new_group=classification.get("is_new_group", True),
                        is_new_feature=classification.get("is_new_feature", True),
                        ai_confidence=classification.get("confidence", ""),
                        status="pending",
                    )
                    session.add(review)
                await session.commit()
        except Exception:
            pass  # classification failure must never break the main analysis

    except Exception as exc:
        async with session_factory() as session:
            result = await session.execute(select(Task).where(Task.id == task_id))
            task = result.scalar_one_or_none()
            if task:
                task.status = Task.STATUS_FAILED
                task.error_message = str(exc)
                await session.commit()
