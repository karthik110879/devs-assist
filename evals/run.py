"""Score the evaluation questions on the ingested repos.

`python -m evals.run --retrieval` scores search. `python -m evals.run --answers` asks the model.
"""

import argparse
import asyncio
import re
import sys
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from asyncpg import Pool
from neo4j import AsyncDriver

from app.connectors.llm.base import ChatModel, LLMError
from app.connectors.llm.connector import LLMConnector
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
from app.engine.retrieval.scope import verify_scope
from app.engine.retrieval.search import SIGNALS, hybrid_search
from app.engine.retrieval.source import SourceReader
from app.engine.store.schema import ensure_schema
from app.modules.query.service import query_budgets
from evals.answer_report import render_answers, score_rows
from evals.answers import MODES as ANSWER_MODES
from evals.answers import RESULTS_DIR, AnswerRun, Limits, RunResults
from evals.dataset import Dataset, load_datasets
from evals.judge import judge
from evals.metrics import TOP, Hit, load_grades, save_grades, score
from evals.pinned import EvalError, check_answers, pin_repo
from evals.report import QuestionResult, render_report

# `text` is keyword search over docs and config, which have no chunks in Neo4j.
MODES = {
    "vector only": ("vector",),
    "keyword only": ("keyword", "text"),
    "hybrid": SIGNALS,
    "hybrid without vectors": tuple(signal for signal in SIGNALS if signal != "vector"),
}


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
        (dataset, await pin_repo(pool, driver, database, dataset, model_name))
        for dataset in datasets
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


async def _run_answers(args: argparse.Namespace) -> str:
    settings = get_settings()
    postgres, neo4j = PostgresConnector(settings), Neo4jConnector(settings)
    llm = LLMConnector(settings, postgres)
    try:
        await postgres.connect()
        await neo4j.connect()
        await llm.connect()
        if postgres.pool is None or neo4j.driver is None or llm.model is None:
            raise EvalError("Postgres, Neo4j, and the LLM must all be configured and reachable")
        # Creates the table that counts requests, in case the app has never run.
        await ensure_schema(postgres.pool)
        run = AnswerRun(
            postgres.pool,
            neo4j.driver,
            neo4j.database,
            llm.model,
            Limits(*query_budgets(settings)),
            requests_left=llm.requests_left,
            model_name=settings.embedding_model,
            dimensions=settings.embedding_dimensions,
            effort=settings.llm_reasoning_effort,
        )
        datasets = load_datasets()
        results = await run.run(
            datasets,
            name=args.name,
            modes=args.modes,
            questions=args.questions,
            limit=args.limit,
            report_only=args.report_only,
        )
        grades_file = RESULTS_DIR / args.name / "grades.toml"
        if args.judge:
            await judge_answers(results, grades_file, llm.model, llm.requests_left)
        rows = score_rows(results, load_grades(grades_file))
        if results.stopped:
            print(f"Not finished: {results.stopped}.", file=sys.stderr)
        return render_answers(datasets, results, rows, args.name)
    finally:
        await llm.close()
        await neo4j.close()
        await postgres.close()


async def judge_answers(
    results: RunResults,
    path: Path,
    model: ChatModel,
    requests_left: Callable[[], Awaitable[int | None]],
) -> None:
    """Grade what has no grade yet, and save after each one. Grades by hand are never replaced."""
    grades = load_grades(path)
    rows = score_rows(results, grades)
    graded = {(row.task.question.id, row.task.mode) for row in rows if row.grade}
    for task in results.tasks:
        key, record = (task.question.id, task.mode), results.records.get(task.name)
        if record is None or key in graded:
            continue
        if key in grades and grades[key].by == "hand":
            print(f"The hand grade of {task.name} is outdated. Grade it again.", file=sys.stderr)
            continue
        if await requests_left() == 0:
            print("Not all answers are graded: no request is left today.", file=sys.stderr)
            return
        try:
            grade = await judge(model, task.question, task.mode, record["result"]["answer"])
        except LLMError as error:
            print(f"The judge stopped: {type(error).__name__}.", file=sys.stderr)
            return
        if grade is None:
            print(f"The grades of {task.name} could not be read.", file=sys.stderr)
            continue
        grades[key] = grade
        save_grades(path, grades)


def _count(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _run_name(text: str) -> str:
    if not re.fullmatch(r"[\w-]+", text):
        raise argparse.ArgumentTypeError("use letters, digits, - and _")
    return text


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Score the evaluation questions.")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--retrieval", action="store_true", help="score search, without a model")
    what.add_argument("--answers", action="store_true", help="ask the model. This spends quota")
    parser.add_argument("--output", type=Path, help="also save the report to this file")
    answers = parser.add_argument_group("with --answers")
    answers.add_argument(
        "--name", type=_run_name, default="default", help="a run to start, or to go on with"
    )
    answers.add_argument("--modes", nargs="+", choices=ANSWER_MODES, default=list(ANSWER_MODES))
    answers.add_argument("--questions", nargs="+", default=[], help="only these question ids")
    answers.add_argument("--limit", type=_count, help="ask at most this many this time")
    after = answers.add_mutually_exclusive_group()
    after.add_argument("--judge", action="store_true", help="grade answers, one request each")
    after.add_argument(
        "--report-only", action="store_true", help="report what is saved, and ask nothing"
    )
    return parser


def main() -> int:
    args = _parser().parse_args()
    try:
        report = asyncio.run(_run_answers(args) if args.answers else _run())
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
