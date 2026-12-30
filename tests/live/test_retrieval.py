"""Retrieval checks against the Neo4j in `.env`. Run with `pytest -m live`.

Each check runs on Neo4j and on the fake, and both must agree. Source text stays in the fake pool.
Two copies of one repo are indexed, so a query that forgets its repo filter returns doubles.
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fake_llm import FakeChatModel, tool_reply
from retrieval_world import World, fixture_files

from app.connectors.llm.base import ToolCall
from app.connectors.neo4j import Neo4jConnector
from app.core.config import Settings
from app.engine.agent import PLAN_BUDGET, Answer, Investigation
from app.engine.graph.nodes import delete_repo_graph
from app.engine.graph.schema import ensure_schema
from app.engine.retrieval import index
from app.engine.retrieval.errors import RetrievalTimeout
from app.engine.retrieval.graph import (
    CLASS_METHODS,
    SHORTEST_PATH,
    START_NODES,
    explore,
    find_path,
    neighbors_query,
)
from app.engine.retrieval.index import read_rows
from app.engine.retrieval.overview import KEY_SYMBOLS, repo_overview
from app.engine.retrieval.references import find_callers, find_references
from app.engine.retrieval.scope import PinnedRepo
from app.engine.retrieval.search import find_symbol, hybrid_search
from app.engine.retrieval.source import grep

pytestmark = pytest.mark.live

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
ROUTES = "config/routes.rb"
JOBS = "app/controllers/jobs_controller.rb::JobsController"
JOB = "app/models/job.rb::Job"
FILES = {
    **fixture_files("rails_app"),
    "README.md": "# Board\n\nHow to deploy.\n",
    "lib/cycle.py": "import os\ndef a():\n    b()\ndef b():\n    a()\n",
}

Check = Callable[[World, PinnedRepo], Awaitable[Any]]


@pytest.fixture(scope="module")
def runner() -> Iterator[Callable[[Check], tuple[Any, Any]]]:
    """Run a check on both backends, inside one event loop that keeps the driver open."""
    settings = Settings(_env_file=ENV_FILE)
    if not settings.neo4j_configured:
        pytest.skip("Neo4j is not configured in .env")
    with asyncio.Runner() as loop:
        connector = Neo4jConnector(settings)
        loop.run(connector.connect())
        assert connector.driver is not None
        loop.run(ensure_schema(connector.driver, connector.database, settings.embedding_dimensions))
        real, fake = World(connector.driver, connector.database), World()
        repos: list[PinnedRepo] = []
        try:
            for world in (real, fake):
                repos.append(loop.run(world.add("repo", FILES)))
                loop.run(world.add("copy", FILES))
            yield lambda check: (
                loop.run(check(real, repos[0])),
                loop.run(check(fake, repos[1])),
            )
        finally:
            for repo_id in real.pool.repositories:
                loop.run(delete_repo_graph(connector.driver, connector.database, str(repo_id)))
            loop.run(connector.close())


def _walk(*names: str, **options: Any) -> Check:
    return lambda world, repo: explore(world.driver, world.database, repo, names, **options)


def _path(start: str, end: str) -> Check:
    return lambda world, repo: find_path(world.driver, world.database, repo, start, end)


def _references(name: str) -> Check:
    return lambda world, repo: find_references(
        world.reader, world.driver, world.database, repo, name
    )


def _callers(*names: str, **options: Any) -> Check:
    return lambda world, repo: find_callers(world.driver, world.database, repo, names, **options)


@pytest.mark.parametrize(
    "check",
    [
        _walk(ROUTES, hops=4),
        _walk(ROUTES, hops=2, fan_out=3),
        _walk(ROUTES, hops=4, max_nodes=8),
        _walk(JOB, direction="in"),
        _walk(JOB, direction="both", hops=2),
        _walk("lib/cycle.py::a", hops=4),
        _walk("lib/cycle.py", direction="both", hops=3, edge_kinds=["IMPORTS", "DEFINES"]),
        _path(ROUTES, JOB),
        _path(JOB, ROUTES),
        _path(ROUTES, "app/views/jobs/_form.html.erb"),
        _path("app/views/shared/_footer.html.erb", f"{JOB}.sync"),
        _references(JOB),
        _references(f"{JOB}.publish!"),
        _callers(JOB, "app/services/notifier.rb::Notifier.call"),
        _callers("app/views/shared/_footer.html.erb", include_imports=True),
        lambda world, repo: grep(world.reader, world.driver, world.database, repo, "job_params"),
        lambda world, repo: find_symbol(world.driver, world.database, repo, "JobsController#show"),
    ],
)
def test_neo4j_and_the_fake_agree(runner: Callable, check: Check) -> None:
    real, fake = runner(check)
    if isinstance(real, list):
        real, fake = ([item for item in found if item.exact] for found in (real, fake))
    assert real == fake


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("explore_graph", {"symbols": [ROUTES], "hops": 3}),
        ("explore_graph", {"symbols": ["Job"], "direction": "both", "hops": 2}),
        ("explore_graph", {"symbols": [ROUTES], "target": "Job"}),
        ("explore_graph", {"symbols": ["Job"], "target": ROUTES}),
        ("find_references", {"symbol": "Job"}),
        ("read_code", {"symbols": ["JobsController.create", "Job", "README.md"]}),
        ("grep_code", {"pattern": "job_params"}),
        ("repo_overview", {}),
    ],
)
def test_tools_show_the_same_text(runner: Callable, tool: str, arguments: dict) -> None:
    async def _check(world: World, repo: PinnedRepo) -> Any:
        return await world.toolbox(repo).run(ToolCall("c1", tool, arguments))

    real, fake = runner(_check)
    assert not real.result.is_error
    assert real == fake


def test_an_investigation_runs_the_same(runner: Callable) -> None:
    async def _check(world: World, repo: PinnedRepo) -> Any:
        model = FakeChatModel(
            tool_reply(
                ("find_references", {"symbol": "Job"}),
                ("explore_graph", {"symbols": [ROUTES], "hops": 2}),
            ),
            tool_reply(
                ("submit_answer", {"kind": "answer", "answer": "Done [E1]", "confidence": "high"})
            ),
        )
        investigation = Investigation("How is a job created?", world.toolbox(repo), model)
        ending = await investigation.run()
        assert isinstance(ending, Answer) and ending.stop_reason == "answered"
        assert not any(item.is_error for item in model.requests[-1][1][-1].results)
        return [step.tool for step in investigation.steps]

    real, fake = runner(_check)
    # Parallel tools are listed in the order they finish, which is up to the database.
    assert sorted(real[-2:]) == sorted(fake[-2:]) and set(real) == set(fake)


def test_a_plan_is_checked_the_same(runner: Callable) -> None:
    async def _check(world: World, repo: PinnedRepo) -> Any:
        path = "app/services/notifier.rb"
        change = {"path": path, "action": "modify", "symbols": ["Notifier.call"], "code": "# new"}
        plan = {
            "title": "Urgent mail",
            "goal": "Mail urgent jobs first",
            "current_behavior": "It does nothing [E1]",
            "approach": "Add an option",
            "steps": [{"description": "Add it", "files": [change]}],
            "tests": [],
            "acceptance_criteria": [],
            "confidence": "high",
        }
        toolbox = world.toolbox(repo)
        toolbox.evidence.add(repo, path, 1, 4)
        model = FakeChatModel(*[tool_reply(("submit_plan", plan))] * 3)
        budget = replace(PLAN_BUDGET, review_rounds=0)
        ending = await Investigation("Plan it", toolbox, model, plan_budget=budget).run()
        assert isinstance(ending, Answer) and ending.plan is not None
        return ending.text, ending.limitations, model.requests[-1][1][-1].results[0].content

    real, fake = runner(_check)
    assert real == fake
    assert "app/controllers/jobs_controller.rb uses Notifier.call" in real[2]


def test_overview_agrees(runner: Callable) -> None:
    def _check(world: World, repo: PinnedRepo) -> Awaitable[Any]:
        return repo_overview(world.reader, world.pool, world.driver, world.database, repo)

    real, fake = runner(_check)
    assert real.key_symbols == fake.key_symbols != ()
    assert real.languages == fake.languages


@pytest.mark.parametrize(
    ("query", "options", "first"),
    [
        ("JobsController.create", {}, f"{JOBS}.create"),
        ("how to deploy", {}, "README.md"),
        ("publish job", {"kinds": ["Method"], "path": "app/models"}, f"{JOB}.publish!"),
        ("job", {"kinds": ["File"], "path": "app/views/**/*.erb"}, None),
    ],
)
def test_hybrid_search_finds_only_this_repo(
    runner: Callable, query: str, options: dict, first: str | None
) -> None:
    async def _check(world: World, repo: PinnedRepo) -> tuple[Any, PinnedRepo]:
        found = await hybrid_search(
            world.reader,
            world.driver,
            world.database,
            [repo],
            query,
            limit=30,
            **world.search_options,
            **options,
        )
        return found, repo

    for result, repo in runner(_check):
        names = [hit.name for hit in result.hits]
        assert names and len(names) == len(set(names))
        assert first is None or names[0] == first
        assert result.vectors_used
        assert {hit.repo for hit in result.hits} == {repo}
        if "kinds" in options:
            assert {hit.kind for hit in result.hits} == set(options["kinds"])
            root = options["path"].partition("/**")[0]
            assert all(hit.path.startswith(root) for hit in result.hits)


@pytest.mark.parametrize(
    "query",
    [
        START_NODES,
        CLASS_METHODS,
        SHORTEST_PATH,
        neighbors_query("both", ["CALLS", "REFERENCES"]),
        index.FILE_SYMBOLS,
        KEY_SYMBOLS,
    ],
)
def test_queries_use_indexes(runner: Callable, query: str) -> None:
    async def _plan(world: World, repo: PinnedRepo) -> str:
        if not hasattr(world.driver, "statements"):  # The fake has no query planner.
            params = {
                "ids": [f"{repo.graph_id}:{JOB}"],
                "from_ids": [f"{repo.graph_id}:{ROUTES}"],
                "to_ids": [f"{repo.graph_id}:{JOB}"],
                "repo_id": repo.graph_id,
                "paths": [ROUTES],
                "limit": 5,
                "fan_out": 5,
            }
            async with world.driver.session(database=world.database) as session:
                result = await session.run("EXPLAIN " + query, params)
                return str((await result.consume()).plan)
        return ""

    plan, _ = runner(_plan)
    assert "IndexSeek" in plan
    assert "AllNodesScan" not in plan
    assert "NodeByLabelScan" not in plan


def test_slow_query_is_stopped(runner: Callable, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(index, "QUERY_TIMEOUT_SECONDS", 1.0)
    slow = "UNWIND range(1, 100000) AS a UNWIND range(1, 100000) AS b RETURN sum(a * b) AS total"

    async def _check(world: World, repo: PinnedRepo) -> None:
        if not hasattr(world.driver, "statements"):
            with pytest.raises(RetrievalTimeout):
                await read_rows(world.driver, world.database, slow, {})

    runner(_check)
