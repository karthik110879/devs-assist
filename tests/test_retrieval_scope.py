import asyncio

import pytest
from fake_neo4j import FakeNeo4jDriver

from app.engine.embed.writer import write_embedding_model
from app.engine.graph.errors import Neo4jUnavailable
from app.engine.graph.schema import INDEX_VERSION
from app.engine.retrieval.errors import StaleIndex
from app.engine.retrieval.scope import require_current_index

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
