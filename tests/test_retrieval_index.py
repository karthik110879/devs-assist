import asyncio

import pytest
from fake_neo4j import FakeNeo4jDriver

from app.engine.graph.errors import Neo4jUnavailable
from app.engine.graph.terms import expand_text
from app.engine.retrieval.index import (
    find_symbols,
    search_chunks_by_text,
    search_chunks_by_vector,
    search_symbols,
)

LARGE = "11111111-1111-1111-1111-111111111111"
SMALL = "22222222-2222-2222-2222-222222222222"


def _add_chunk(driver: FakeNeo4jDriver, repo_id: str, name: str, vector: list[float]) -> None:
    driver.nodes.append(
        {
            "labels": ["CodeChunk"],
            "id": f"{repo_id}:{name}",
            "repo_id": repo_id,
            "file_path": f"{name}.py",
            "kind": "function",
            "start_line": 1,
            "end_line": 5,
            "part": 0,
            "search_text": expand_text(name),
            "embedding": vector,
        }
    )


def _add_symbol(driver: FakeNeo4jDriver, repo_id: str, kind: str, path: str, name: str) -> None:
    driver.nodes.append(
        {
            "labels": [kind],
            "id": f"{repo_id}:{path}::{name}",
            "repo_id": repo_id,
            "name": name,
            "qualified_name": f"{path}::{name}",
            "file_path": path,
            "start_line": 3,
            "end_line": 9,
            "search_name": expand_text(name),
        }
    )


@pytest.fixture
def driver() -> FakeNeo4jDriver:
    driver = FakeNeo4jDriver()
    for number in range(50):
        _add_chunk(driver, LARGE, f"userProfile{number}", [1.0, 0.0])
        _add_symbol(driver, LARGE, "Function", f"large{number}.py", "loadUserProfile")
    for number in range(4):
        _add_chunk(driver, SMALL, f"loadUserProfile{number}", [1.0, float(number + 1)])
    _add_symbol(driver, SMALL, "Function", "b.py", "loadUserProfile")
    _add_symbol(driver, SMALL, "Method", "a.py", "loadUserProfile")
    _add_symbol(driver, SMALL, "Class", "a.py", "Invoice")
    return driver


def test_vector_search_fills_the_limit_from_one_repo(driver: FakeNeo4jDriver) -> None:
    hits = asyncio.run(search_chunks_by_vector(driver, "neo4j", SMALL, [1.0, 0.0], limit=3))

    assert [hit["file_path"] for hit in hits] == [
        "loadUserProfile0.py",
        "loadUserProfile1.py",
        "loadUserProfile2.py",
    ]
    assert {hit["repo_id"] for hit in hits} == {SMALL}
    assert len(driver.statements) == 1


def test_vector_search_scores_every_chunk_when_the_index_returns_too_few(
    driver: FakeNeo4jDriver,
) -> None:
    driver.vector_search_cap = 2

    hits = asyncio.run(search_chunks_by_vector(driver, "neo4j", SMALL, [1.0, 0.0], limit=4))

    assert len(driver.statements) == 2
    assert len({hit["id"] for hit in hits}) == 4
    assert {hit["repo_id"] for hit in hits} == {SMALL}


def test_text_search_matches_split_identifiers_in_one_repo(driver: FakeNeo4jDriver) -> None:
    hits = asyncio.run(search_chunks_by_text(driver, "neo4j", SMALL, "user profile", limit=4))

    assert len(hits) == 4
    assert {hit["repo_id"] for hit in hits} == {SMALL}
    assert set(hits[0]) == {
        "id", "repo_id", "file_path", "kind", "start_line", "end_line", "part", "score",
        "owner_kind", "owner_name", "owner_start_line", "owner_end_line",
    }


def test_symbol_search_finds_camel_case_names(driver: FakeNeo4jDriver) -> None:
    hits = asyncio.run(search_symbols(driver, "neo4j", SMALL, "where is the user profile?"))

    assert [(hit["kind"], hit["name"]) for hit in hits] == [
        ("Method", "loadUserProfile"),
        ("Function", "loadUserProfile"),
    ]
    assert hits[0]["qualified_name"] == "a.py::loadUserProfile"


@pytest.mark.parametrize("search", [search_chunks_by_text, search_symbols])
def test_query_without_words_skips_neo4j(driver: FakeNeo4jDriver, search) -> None:
    assert asyncio.run(search(driver, "neo4j", SMALL, " ?! *:* ")) == []
    assert driver.statements == []


def test_find_symbols_is_exact_and_filters_kinds(driver: FakeNeo4jDriver) -> None:
    def find(name: str, **options: object) -> list[tuple[str, str]]:
        hits = asyncio.run(find_symbols(driver, "neo4j", SMALL, name, **options))
        assert {hit["repo_id"] for hit in hits} <= {SMALL}
        return [(hit["kind"], hit["file_path"]) for hit in hits]

    assert find("loadUserProfile") == [("Method", "a.py"), ("Function", "b.py")]
    assert find("loadUserProfile", kinds=["Function"]) == [("Function", "b.py")]
    assert find("loadUserProfile", limit=1) == [("Method", "a.py")]
    assert find("loaduserprofile") == []


@pytest.mark.parametrize("kinds", [[], ["Repo"], ["Class) DETACH DELETE (n"]])
def test_find_symbols_rejects_unknown_kinds(driver: FakeNeo4jDriver, kinds: list[str]) -> None:
    with pytest.raises(ValueError, match="Symbol kinds"):
        asyncio.run(find_symbols(driver, "neo4j", SMALL, "Invoice", kinds=kinds))
    assert driver.statements == []


def test_search_requires_a_driver() -> None:
    with pytest.raises(Neo4jUnavailable, match="Neo4j is not configured"):
        asyncio.run(search_chunks_by_vector(None, "neo4j", SMALL, [1.0]))
