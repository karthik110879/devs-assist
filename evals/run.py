"""Score retrieval on the ingested evaluation repos: `python -m evals.run --retrieval`."""

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from asyncpg import Pool
from neo4j import AsyncDriver

from app.connectors.neo4j import Neo4jConnector
from app.connectors.postgres import PostgresConnector
from app.core.config import get_settings
from app.engine.embed.model import Embedder
from app.engine.retrieval.errors import (
    RepoNotFound,
    RepoNotReady,
    RetrievalTimeout,
    SnapshotChanged,
    StaleIndex,
)
from app.engine.retrieval.index import symbols_in_files
from app.engine.retrieval.scope import PinnedRepo, open_scope, verify_scope
from app.engine.retrieval.search import SIGNALS, hybrid_search
from app.engine.retrieval.source import SourceReader
from app.engine.store.postgres import list_repos
from evals.dataset import Dataset, load_datasets
from evals.metrics import TOP, Hit, score
from evals.report import QuestionResult, render_report

# `text` is keyword search over docs and config, which have no chunks in Neo4j.
MODES = {
    "vector only": ("vector",),
    "keyword only": ("keyword", "text"),
    "hybrid": SIGNALS,
    "hybrid without vectors": tuple(signal for signal in SIGNALS if signal != "vector"),
}


class EvalError(Exception):
    """Raised when the questions cannot be scored fairly. The message says what to fix."""


async def evaluate(
    pool: Pool | None,
    driver: AsyncDriver | None,
    database: str,
    datasets: Sequence[Dataset],
    *,
    model_name: str,
    dimensions: int,
    embedder: Embedder | None = None,
) -> str:
    """Check every dataset against its ingested repo, then score each search mode."""
    reader = SourceReader(pool)
    pinned = [
        (dataset, await _pin(pool, driver, database, dataset, model_name)) for dataset in datasets
    ]
    for dataset, repo in pinned:
        await check_answers(reader, driver, database, repo, dataset)

    results: list[QuestionResult] = []
    for dataset, repo in pinned:
        for question in dataset.questions:
            if not question.expected:
                continue
            scores = {}
            for mode, signals in MODES.items():
                found = await hybrid_search(
                    reader,
                    driver,
                    database,
                    [repo],
                    question.search_text,
                    model_name=model_name,
                    dimensions=dimensions,
                    embedder=embedder,
                    limit=TOP,
                    signals=signals,
                )
                if "vector" in signals and not found.vectors_used:
                    raise EvalError("The embedding model did not load, so vectors cannot be scored")
                scores[mode] = score(
                    question.expected, [Hit(hit.name, hit.path) for hit in found.hits]
                )
            results.append(QuestionResult(dataset, question, scores))
        await verify_scope(pool, [repo])
    return render_report(datasets, results, MODES, model_name)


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


async def _pin(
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


async def _run() -> str:
    settings = get_settings()
    postgres, neo4j = PostgresConnector(settings), Neo4jConnector(settings)
    options: dict[str, Any] = {
        "model_name": settings.embedding_model,
        "dimensions": settings.embedding_dimensions,
    }
    try:
        await postgres.connect()
        await neo4j.connect()
        if postgres.pool is None or neo4j.driver is None:
            raise EvalError("Postgres and Neo4j must both be configured and reachable")
        return await evaluate(
            postgres.pool, neo4j.driver, neo4j.database, load_datasets(), **options
        )
    finally:
        await neo4j.close()
        await postgres.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Score retrieval on the evaluation questions.")
    parser.add_argument("--retrieval", action="store_true", required=True)
    parser.add_argument("--output", type=Path, help="also save the report to this file")
    args = parser.parse_args()
    try:
        report = asyncio.run(_run())
    except (
        EvalError,
        RepoNotFound,
        RepoNotReady,
        RetrievalTimeout,
        SnapshotChanged,
        StaleIndex,
    ) as exc:
        print(f"Evaluation stopped: {exc}", file=sys.stderr)
        return 1
    print(report)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
