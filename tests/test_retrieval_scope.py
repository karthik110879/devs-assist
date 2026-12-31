import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fake_neo4j import FakeNeo4jDriver
from retrieval_world import MODEL, World

from app.engine.embed.writer import write_embedding_model
from app.engine.graph.errors import Neo4jUnavailable
from app.engine.graph.schema import INDEX_VERSION
from app.engine.retrieval.errors import (
    RepoNotFound,
    RepoNotReady,
    SnapshotChanged,
    StaleIndex,
)
from app.engine.retrieval.scope import open_scope, require_current_index, verify_scope

REPO_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"


def _driver(index_version: int | None, embedding_model: str | None) -> FakeNeo4jDriver:
    driver = FakeNeo4jDriver()
    driver.add_node(repo_id=REPO_ID, node_id=REPO_ID, labels=["Repo"])
    if index_version is not None:
        driver.nodes[0]["index_version"] = index_version
    if embedding_model is not None:
        asyncio.run(write_embedding_model(driver, "neo4j", REPO_ID, embedding_model))
    return driver


def _check(driver: FakeNeo4jDriver | None) -> None:
    asyncio.run(require_current_index(driver, "neo4j", REPO_ID, "model-a"))


def test_current_index_passes() -> None:
    driver = _driver(INDEX_VERSION, "model-a")
    _check(driver)
    assert len(driver.nodes) == 1


@pytest.mark.parametrize(
    ("driver", "message"),
    [
        (FakeNeo4jDriver(), "has no index"),
        (_driver(None, "model-a"), "out of date"),
        (_driver(INDEX_VERSION - 1, "model-a"), "out of date"),
        (_driver(INDEX_VERSION, "model-b"), "different embedding model"),
        (_driver(INDEX_VERSION, None), "different embedding model"),
    ],
)
def test_stale_index_asks_for_reingest(driver: FakeNeo4jDriver, message: str) -> None:
    with pytest.raises(StaleIndex, match=f"{message}.*re-ingest"):
        _check(driver)


def test_missing_driver_raises() -> None:
    with pytest.raises(Neo4jUnavailable):
        _check(None)


@pytest.fixture
def world() -> World:
    return World()


def _open(world: World, *repo_ids: UUID, model: str = MODEL):
    return asyncio.run(open_scope(world.pool, world.driver, "neo4j", repo_ids, model))


def test_scope_pins_each_ready_repo(world: World) -> None:
    first = asyncio.run(world.add("one", {"a.py": "x = 1\n"}))
    second = asyncio.run(world.add("two", {"a.py": "x = 1\n"}))

    assert _open(world, first.repo_id, second.repo_id) == (first, second)
    asyncio.run(verify_scope(world.pool, [first, second]))


def test_scope_rejects_missing_unready_and_stale_repos(world: World) -> None:
    repo = asyncio.run(world.add("one", {"a.py": "x = 1\n"}))

    with pytest.raises(RepoNotFound):
        _open(world, uuid4())
    with pytest.raises(StaleIndex):
        _open(world, repo.repo_id, model="other-model")
    world.pool.repositories[repo.repo_id]["status"] = "embedding"
    with pytest.raises(RepoNotReady, match="one is not ready"):
        _open(world, repo.repo_id)


def test_scope_needs_one_or_two_different_repos(world: World) -> None:
    repo_id = uuid4()
    for repo_ids in ([], [repo_id, repo_id], [uuid4(), uuid4(), uuid4()]):
        with pytest.raises(ValueError, match="1 to 2 different"):
            _open(world, *repo_ids)


@pytest.mark.parametrize(
    "change",
    [
        {"last_ingested_at": datetime(2030, 1, 1, tzinfo=UTC)},
        {"commit_sha": "def456"},
        {"status": "cloning"},
    ],
)
def test_changed_repo_fails_the_final_check(world: World, change: dict) -> None:
    repo = asyncio.run(world.add("one", {"a.py": "x = 1\n"}))
    world.pool.repositories[repo.repo_id].update(change)

    with pytest.raises(SnapshotChanged, match="one changed"):
        asyncio.run(verify_scope(world.pool, [repo]))


def test_deleted_repo_fails_the_final_check(world: World) -> None:
    repo = asyncio.run(world.add("one", {"a.py": "x = 1\n"}))
    del world.pool.repositories[repo.repo_id]

    with pytest.raises(SnapshotChanged):
        asyncio.run(verify_scope(world.pool, [repo]))
