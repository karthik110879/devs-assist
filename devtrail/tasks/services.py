"""
Analysis service: identifies relevant GitHub repos, fetches code context,
then calls Claude to produce a structured story analysis.
"""
import json
import re
import anthropic
import requests
from django.conf import settings
from django.db import connection as db_connection

from accounts.crypto import decrypt_token

SHORTCUT_API = 'https://api.app.shortcut.com/api/v3'

GITHUB_API = 'https://api.github.com'
CLAUDE_MODEL = 'claude-sonnet-4-6'

# Max files to fetch per repo to stay within token limits
MAX_FILES_PER_REPO = 20
# File extensions worth reading for code context
CODE_EXTENSIONS = {
    '.py', '.js', '.ts', '.tsx', '.jsx', '.go', '.rb', '.java',
    '.cs', '.php', '.rs', '.swift', '.kt', '.md', '.yaml', '.yml', '.json',
}


def _github_headers(token: str) -> dict:
    return {'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json'}


def _fetch_user_repos(token: str) -> tuple[list[dict], list[dict]]:
    """
    Returns (accessible_repos, inaccessible_repos).
    Each repo dict has: full_name, name, description, language, private.
    GitHub already filters to repos the user can read, so inaccessible list
    is for repos that error during content fetch later.
    """
    repos = []
    page = 1
    while True:
        resp = requests.get(
            f'{GITHUB_API}/user/repos',
            headers=_github_headers(token),
            params={'per_page': 100, 'page': page, 'sort': 'updated'},
            timeout=10,
        )
        if resp.status_code != 200:
            break
        batch = resp.json()
        if not batch:
            break
        for r in batch:
            repos.append({
                'full_name': r['full_name'],
                'name': r['name'],
                'description': r.get('description') or '',
                'language': r.get('language') or '',
                'private': r.get('private', False),
            })
        page += 1
        if page > 5:  # cap at 500 repos
            break
    return repos


def _identify_relevant_repos(client: anthropic.Anthropic, task_description: str, repos: list[dict]) -> list[str]:
    """Ask Claude which repos are relevant for this task. Returns list of full_names."""
    if not repos:
        return []

    repo_list = '\n'.join(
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
Example: ["acme/pp-api", "acme/pp-web"]
If no repository is clearly relevant, return the single most likely one.
Return JSON only, no explanation."""

    message = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=500,
        messages=[{'role': 'user', 'content': prompt}],
    )
    text = message.content[0].text.strip()
    # Strip markdown code fences if present
    if text.startswith('```'):
        text = text.split('\n', 1)[1].rsplit('```', 1)[0].strip()
    return json.loads(text)


def _fetch_repo_default_branch(token: str, full_name: str) -> tuple[str, str | None]:
    """Returns (default_branch_name, error)."""
    resp = requests.get(
        f'{GITHUB_API}/repos/{full_name}',
        headers=_github_headers(token),
        timeout=10,
    )
    if resp.status_code == 403:
        return '', f"No read access to {full_name}"
    if resp.status_code == 404:
        return '', f"Repository {full_name} not found or is private"
    if resp.status_code != 200:
        return '', f"GitHub returned {resp.status_code} for {full_name}"
    return resp.json().get('default_branch', 'main'), None


def _fetch_repo_file_tree(token: str, full_name: str) -> tuple[list[dict], str | None]:
    """
    Returns (file_list, error).
    file_list: [{path, type}] for all files in repo (top 300).
    error: None if successful, error string if 403/404/other.
    """
    branch, err = _fetch_repo_default_branch(token, full_name)
    if err:
        return [], err

    resp = requests.get(
        f'{GITHUB_API}/repos/{full_name}/git/trees/{branch}',
        headers=_github_headers(token),
        params={'recursive': '1'},
        timeout=15,
    )
    if resp.status_code == 403:
        return [], f"No read access to {full_name}"
    if resp.status_code == 404:
        return [], f"Repository {full_name} not found or branch '{branch}' does not exist"
    if resp.status_code != 200:
        return [], f"GitHub returned {resp.status_code} for {full_name}"

    tree = resp.json().get('tree', [])
    files = [
        {'path': item['path'], 'type': item['type']}
        for item in tree
        if item['type'] == 'blob'
    ]
    return files[:300], None


def _fetch_file_content(token: str, full_name: str, path: str) -> str | None:
    """Fetch raw content of a single file. Returns None if inaccessible or too large."""
    resp = requests.get(
        f'{GITHUB_API}/repos/{full_name}/contents/{path}',
        headers=_github_headers(token),
        timeout=10,
    )
    if resp.status_code != 200:
        return None
    data = resp.json()
    if data.get('encoding') == 'base64' and data.get('size', 0) < 50_000:
        import base64
        try:
            return base64.b64decode(data['content']).decode('utf-8', errors='replace')
        except Exception:
            return None
    return None


def _select_key_files(files: list[dict], task_description: str) -> list[str]:
    """
    Pick the most relevant files to read based on task description keywords
    and file extension. Caps at MAX_FILES_PER_REPO.
    """
    keywords = set(task_description.lower().split())
    scored = []
    for f in files:
        path = f['path']
        ext = '.' + path.rsplit('.', 1)[-1] if '.' in path else ''
        if ext not in CODE_EXTENSIONS:
            continue
        # Score: +1 for each keyword found in path, +2 for root-level files
        score = sum(1 for kw in keywords if kw in path.lower())
        if '/' not in path:
            score += 2
        scored.append((score, path))
    scored.sort(key=lambda x: -x[0])
    return [path for _, path in scored[:MAX_FILES_PER_REPO]]


def _build_code_context(token: str, full_name: str, files: list[dict], task_description: str) -> str:
    """Build a code context string from key files in a repo."""
    key_paths = _select_key_files(files, task_description)
    context_parts = [f"=== Repository: {full_name} ==="]
    context_parts.append("File tree (first 100 files):")
    context_parts.append('\n'.join(f['path'] for f in files[:100]))
    context_parts.append('\nKey file contents:')

    for path in key_paths:
        content = _fetch_file_content(token, full_name, path)
        if content:
            context_parts.append(f'\n--- {path} ---\n{content[:3000]}')

    return '\n'.join(context_parts)


def parse_shortcut_story_id(url_or_id: str) -> str | None:
    """
    Accepts either a numeric story ID ("12345") or a Shortcut story URL
    (https://app.shortcut.com/{workspace}/story/{id}/...) and returns the story ID string.
    Returns None if neither matches.
    """
    url_or_id = url_or_id.strip()
    if url_or_id.isdigit():
        return url_or_id
    match = re.search(r'/story/(\d+)', url_or_id)
    return match.group(1) if match else None


def fetch_shortcut_story(user, story_id: str) -> dict:
    """
    Fetches a Shortcut story by ID using the user's stored API token.
    Returns a dict with: story_id, title, description, story_type, app_url.
    Raises ValueError with a user-facing message on failure.
    """
    if not user.shortcut_api_token:
        raise ValueError("Shortcut is not connected. Add your Shortcut API token from your profile.")

    token = decrypt_token(user.shortcut_api_token)
    resp = requests.get(
        f'{SHORTCUT_API}/stories/{story_id}',
        headers={'Shortcut-Token': token},
        timeout=10,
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
        'story_id': str(data.get('id', story_id)),
        'title': data.get('name', ''),
        'description': data.get('description', ''),
        'story_type': data.get('story_type', 'feature'),
        'app_url': data.get('app_url', ''),
    }


def _run_story_analysis(
    client: anthropic.Anthropic,
    task_description: str,
    jira_id: str,
    code_context: str,
    inaccessible: list[str],
) -> dict:
    """
    Send story + code context to Claude and return structured analysis.
    """
    inaccessible_note = ''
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

    message = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=4000,
        messages=[{'role': 'user', 'content': prompt}],
    )
    text = message.content[0].text.strip()
    if text.startswith('```'):
        text = text.split('\n', 1)[1].rsplit('```', 1)[0].strip()
    return json.loads(text)


def _classify_task_into_feature(
    client: anthropic.Anthropic,
    task,
    analysis_result: dict,
    existing_groups: list[dict],
) -> dict:
    groups_context = ''
    if existing_groups:
        groups_context = 'Existing feature groups and features:\n'
        for g in existing_groups:
            groups_context += f"- Group: {g['group_name']}\n"
            for f in g['features']:
                groups_context += f"  - Feature: {f}\n"
    else:
        groups_context = 'No existing feature groups yet.'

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

    message = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=2000,
        messages=[{'role': 'user', 'content': prompt}],
    )
    text = message.content[0].text.strip()
    if text.startswith('```'):
        text = text.split('\n', 1)[1].rsplit('```', 1)[0].strip()
    return json.loads(text)


def analyse_task(task) -> None:
    """
    Main entry point. Runs the full analysis pipeline for a Task instance.
    Updates task.status and creates/updates TaskAnalysis.
    """
    from .models import TaskAnalysis

    task.status = task.STATUS_ANALYZING
    task.save(update_fields=['status'])

    try:
        user = task.created_by
        if not user.github_access_token:
            raise ValueError("GitHub is not connected. Connect GitHub from your profile to enable story analysis.")

        token = decrypt_token(user.github_access_token)
        client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)

        # Step 1: get all repos the user has access to
        all_repos = _fetch_user_repos(token)
        if not all_repos:
            raise ValueError("No GitHub repositories found. Make sure your GitHub account has accessible repositories.")

        # Step 2: ask Claude which repos are relevant
        relevant_full_names = _identify_relevant_repos(client, task.description, all_repos)

        # Step 3: for each relevant repo, fetch file tree (handle access errors)
        code_context_parts = []
        inaccessible = []

        for full_name in relevant_full_names:
            files, error = _fetch_repo_file_tree(token, full_name)
            if error:
                inaccessible.append(f"{full_name}: {error}")
                continue
            context = _build_code_context(token, full_name, files, task.description)
            code_context_parts.append(context)

        code_context = '\n\n'.join(code_context_parts) if code_context_parts else 'No repository code could be accessed.'

        # Step 4: full story analysis
        result = _run_story_analysis(
            client,
            task.description,
            task.jira_id,
            code_context,
            inaccessible,
        )

        # Step 5: save analysis
        analysis, _ = TaskAnalysis.objects.update_or_create(
            task=task,
            defaults={
                'identified_repos': relevant_full_names,
                'inaccessible_repos': inaccessible,
                'summary': result.get('summary', ''),
                'requirements': result.get('requirements', []),
                'acceptance_criteria': result.get('acceptance_criteria', []),
                'gaps': result.get('gaps', []),
                'risks': result.get('risks', []),
                'product_questions': result.get('product_questions', []),
            },
        )

        # Update task title if derived from AI
        if result.get('title') and not task.title:
            task.title = result['title']

        task.status = task.STATUS_COMPLETED
        task.error_message = ''
        task.save(update_fields=['status', 'error_message', 'title'])

        # Step 6: classify task into feature group (non-fatal — analysis is already saved)
        try:
            from features.models import FeatureGroup, FeatureClassificationReview

            existing_groups_qs = FeatureGroup.objects.filter(
                project=task.project
            ).prefetch_related('features')
            existing_groups = [
                {
                    'group_name': g.name,
                    'features': list(g.features.values_list('name', flat=True)),
                }
                for g in existing_groups_qs
            ]

            classification = _classify_task_into_feature(
                client, task, result, existing_groups
            )

            FeatureClassificationReview.objects.update_or_create(
                task=task,
                defaults={
                    'proposed_group_name': classification.get('group_name', ''),
                    'proposed_feature_name': classification.get('feature_name', ''),
                    'proposed_summary_update': classification.get('summary_update', ''),
                    'proposed_test_cases': classification.get('test_cases', []),
                    'is_new_group': classification.get('is_new_group', True),
                    'is_new_feature': classification.get('is_new_feature', True),
                    'ai_confidence': classification.get('confidence', ''),
                    'status': FeatureClassificationReview.STATUS_PENDING,
                },
            )
        except Exception:
            pass  # classification failure must never break the main analysis

    except ValueError as exc:
        # User-facing errors (no GitHub, no repos, no access)
        task.status = task.STATUS_FAILED
        task.error_message = str(exc)
        task.save(update_fields=['status', 'error_message'])

    except Exception as exc:
        task.status = task.STATUS_FAILED
        task.error_message = f"Analysis failed: {str(exc)}"
        task.save(update_fields=['status', 'error_message'])

    finally:
        # Always close the DB connection when running in a background thread.
        # Django does not close thread-local connections automatically, which
        # would otherwise leak connections from the pool.
        db_connection.close()
