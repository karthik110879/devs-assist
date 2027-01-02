"""
Async analysis service: fetches a support conversation from Intercom (read-only — this module
never calls Intercom's reply endpoint), optionally grounds the analysis against our own codebase
via GitHub, then calls Claude for a structured support analysis.

The conversation itself is never persisted. Only the analysis is stored, keyed by conversation id,
with a message-count snapshot so a later change to the conversation is detected without needing
to cache the conversation to notice it.
"""
import json
from typing import Optional

import anthropic
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.crypto import decrypt_token
from app.services.task_analysis import (
    _build_code_context,
    _fetch_repo_file_tree,
    _fetch_user_repos,
    _identify_relevant_repos,
)

INTERCOM_API = "https://api.intercom.io"
CLAUDE_MODEL = "claude-sonnet-4-6"


def _intercom_headers() -> dict:
    return {
        "Authorization": f"Bearer {settings.intercom_access_token}",
        "Accept": "application/json",
        "Intercom-Version": "2.11",
    }


async def fetch_recent_conversations(limit: int = 10) -> list[dict]:
    """The most recently updated conversations. A GET only — never a reply."""
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            f"{INTERCOM_API}/conversations",
            headers=_intercom_headers(),
            params={"per_page": limit},
        )
    if resp.status_code == 401:
        raise ValueError("Intercom access token is invalid or expired.")
    if resp.status_code != 200:
        raise ValueError(f"Intercom returned an unexpected error (HTTP {resp.status_code}).")

    data = resp.json().get("conversations", [])
    return [
        {
            "id": c["id"],
            "updated_at": c.get("updated_at"),
            "message_count": (c.get("statistics") or {}).get("count_conversation_parts", 0),
            "source_subject": (c.get("source") or {}).get("subject", ""),
            "source_body": (c.get("source") or {}).get("body", ""),
            "state": c.get("state", ""),
            "contact_name": ((c.get("source") or {}).get("author") or {}).get("name") or "Anonymous",
            "contact_email": ((c.get("source") or {}).get("author") or {}).get("email") or "",
        }
        for c in data[:limit]
    ]


def _direction_for(author: dict | None) -> str:
    author_type = (author or {}).get("type", "")
    if author_type == "bot":
        return "bot"
    if author_type in ("admin", "team_member"):
        return "outbound"
    return "inbound"  # lead, user, contact — anyone on the customer's side


async def fetch_conversation_detail(conversation_id: str) -> dict:
    """The full conversation as separate messages, each tagged with who sent it. A GET only —
    never a reply."""
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            f"{INTERCOM_API}/conversations/{conversation_id}",
            headers=_intercom_headers(),
        )
    if resp.status_code == 404:
        raise ValueError(f"Intercom conversation {conversation_id} was not found.")
    if resp.status_code != 200:
        raise ValueError(f"Intercom returned an unexpected error (HTTP {resp.status_code}).")

    data = resp.json()
    source = data.get("source") or {}
    messages = []
    if source.get("body"):
        messages.append({
            "body": source["body"],
            "direction": _direction_for(source.get("author")),
            "author_name": (source.get("author") or {}).get("name"),
            "created_at": data.get("created_at"),
        })
    # Fin's bookkeeping parts (attribute updates, language detection, ...) carry no body at all —
    # skip those, or the thread fills up with events that are not actual messages.
    for part in (data.get("conversation_parts") or {}).get("conversation_parts", []):
        if not part.get("body"):
            continue
        messages.append({
            "body": part["body"],
            "direction": _direction_for(part.get("author")),
            "author_name": (part.get("author") or {}).get("name"),
            "created_at": part.get("created_at"),
        })

    author = source.get("author") or {}
    return {
        "id": data["id"],
        "message_count": (data.get("statistics") or {}).get("count_conversation_parts", 0),
        "subject": source.get("subject", ""),
        "messages": messages,
        "contact_name": author.get("name") or "Anonymous",
        "contact_email": author.get("email") or "",
    }


def _format_conversation(messages: list[dict]) -> str:
    """Labelled plain text for the analysis prompt, so Claude knows who said what instead of
    reading an unattributed wall of text."""
    labels = {"inbound": "Customer", "outbound": "Agent", "bot": "Fin (AI agent)"}
    return "\n\n".join(f"{labels.get(m['direction'], m['direction'])}: {m['body']}" for m in messages)


async def _gather_code_context(
    client: anthropic.AsyncAnthropic, conversation_text: str, github_token: str
) -> str:
    """Grounds the analysis in our own code, exactly the way task analysis does: list the calling
    user's repos, let Claude pick the ones relevant to this conversation, then pull key file
    contents from each."""
    all_repos = await _fetch_user_repos(github_token)
    if not all_repos:
        return ""
    relevant_full_names = await _identify_relevant_repos(client, conversation_text, all_repos)
    parts = []
    for full_name in relevant_full_names:
        files, error = await _fetch_repo_file_tree(github_token, full_name)
        if error:
            continue
        parts.append(await _build_code_context(github_token, full_name, files, conversation_text))
    return "\n\n".join(parts)


async def _run_support_analysis(
    client: anthropic.AsyncAnthropic, conversation_text: str, code_context: str
) -> dict:
    code_note = (
        f"\nRelevant code context from our own codebase:\n{code_context}\n"
        if code_context
        else "\nNo code context was available for this conversation.\n"
    )
    prompt = f"""You are a senior support engineer. Read this customer conversation and the code it
likely relates to, then explain what is probably going wrong and draft a reply for a human to review.

Conversation:
{conversation_text}
{code_note}
Return a JSON object with EXACTLY this structure:
{{
  "summary": "2-3 sentence plain-language summary of the issue",
  "likely_cause": "your best explanation of what is causing this, grounded in the code if possible",
  "draft_reply": "a draft reply to the customer — this is never sent automatically, a human reviews and sends it",
  "kb_references": ["KB article titles or ids that are relevant, if any"],
  "verification_queries": [
    {{"type": "sql or medplum or elasticsearch", "query": "the actual query, written out in full",
      "why": "one short sentence: what running this would tell a human"}}
  ]
}}

Never invent a file or function that is not in the code context given. If you are not grounded in the
code, say so plainly in likely_cause instead of guessing. A verification_query must be the real,
ready-to-run query, never a description of one — and only include one when checking real data would
actually help confirm or rule out the theory; an empty list is correct when nothing needs checking, or
when you have no grounded schema to write a query against. These queries are read-only and are for a
human to run in a prod console themselves; never suggest a query that changes data. Return JSON only,
no markdown, no explanation."""

    message = await client.messages.create(
        model=CLAUDE_MODEL, max_tokens=2000, messages=[{"role": "user", "content": prompt}]
    )
    text = message.content[0].text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    return json.loads(text)


async def analyze_conversation(
    conversation_id: str, github_token_encrypted: str | None, session_factory: async_sessionmaker
) -> "SupportAnalysis":
    from app.models.support import SupportAnalysis

    detail = await fetch_conversation_detail(conversation_id)

    async with session_factory() as session:
        result = await session.execute(
            select(SupportAnalysis).where(SupportAnalysis.conversation_id == conversation_id)
        )
        existing = result.scalar_one_or_none()
        if existing and existing.analyzed_message_count == detail["message_count"]:
            return existing  # unchanged conversation: do not spend tokens again — no GitHub needed

    # Only required past this point: a cached, still-fresh analysis never needs GitHub at all.
    if not github_token_encrypted:
        raise PermissionError("GitHub must be connected to ground this analysis in code.")

    client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
    github_token = decrypt_token(github_token_encrypted)
    conversation_text = _format_conversation(detail["messages"])
    code_context = await _gather_code_context(client, conversation_text, github_token)
    ai_result = await _run_support_analysis(client, conversation_text, code_context)

    async with session_factory() as session:
        result = await session.execute(
            select(SupportAnalysis).where(SupportAnalysis.conversation_id == conversation_id)
        )
        row = result.scalar_one_or_none()
        if row is None:
            row = SupportAnalysis(conversation_id=conversation_id)
            session.add(row)
        row.analyzed_message_count = detail["message_count"]
        row.summary = ai_result.get("summary", "")
        row.likely_cause = ai_result.get("likely_cause", "")
        row.draft_reply = ai_result.get("draft_reply", "")
        row.kb_references = ai_result.get("kb_references", [])
        row.verification_queries = ai_result.get("verification_queries", [])
        await session.commit()
        await session.refresh(row)
        return row
