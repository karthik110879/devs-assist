"""Find the ingested repo of a dataset, and check that its answers still fit."""

import json

from asyncpg import Pool
from neo4j import AsyncDriver

from app.engine.retrieval.index import symbols_in_files
from app.engine.retrieval.scope import PinnedRepo, open_scope
from app.engine.retrieval.source import SourceReader
from app.engine.store.postgres import list_repos
from evals.dataset import Dataset


class EvalError(Exception):
    """Raised when the questions cannot be scored fairly. The message says what to fix."""


async def check_answers(
    reader: SourceReader,
    driver: AsyncDriver | None,
    database: str,
    repo: PinnedRepo,
    dataset: Dataset,
) -> None:
    """Raise EvalError if an expected item or evidence range is not in the ingested repo."""
    catalog = await reader.catalog(repo)
    items = {item for question in dataset.questions for item in question.expected}
    paths = sorted({item.partition("::")[0] for item in items if "::" in item})
    rows = await symbols_in_files(driver, database, repo.graph_id, paths)
    known = {*catalog, *(row["qualified_name"] for row in rows)}
    problems = [f"no {item}" for item in sorted(items - known)]
    for question in dataset.questions:
        for fact in question.facts:
            path, start, end = fact.location
            entry = catalog.get(path)
            if entry is None or not 1 <= start <= end <= entry.line_count:
                problems.append(f"no lines {fact.evidence} ({question.id})")
    if problems:
        raise EvalError(f"{dataset.name} does not match its repo: {'; '.join(problems)}")


async def pin_repo(
    pool: Pool | None,
    driver: AsyncDriver | None,
    database: str,
    dataset: Dataset,
    model_name: str,
) -> PinnedRepo:
    source = dataset.repo
    row = next(
        (
            row
            for row in await list_repos(pool)
            if (row["git_url"], row["branch"]) == (source.git_url, source.branch)
        ),
        None,
    )
    if row is None:
        body = _ingest_body(source.git_url, source.branch)
        raise EvalError(f"{dataset.name} is not ingested. Send POST /api/v1/ingest with {body}")
    (repo,) = await open_scope(pool, driver, database, [row["repo_id"]], model_name)
    if repo.commit_sha != source.commit:
        raise EvalError(
            f"{dataset.name} is at commit {repo.commit_sha}, but its answers were written for"
            f" {source.commit}"
        )
    return repo


def _ingest_body(git_url: str, branch: str) -> str:
    return json.dumps({"repos": [{"git_url": git_url, "branch": branch}]})
