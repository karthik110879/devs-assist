"""The query endpoints, with a scripted model and the fixture repo."""

import asyncio
import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fake_llm import FakeChatModel, tool_reply
from fastapi.testclient import TestClient
from neo4j.exceptions import ServiceUnavailable
from retrieval_world import MODEL, WordEmbedder, World
from test_agent_loop import CHOICE, QUESTION, RAILS, READ, SUBMIT, Script, _never
from test_agent_memory import _keep
from test_agent_planning import CODE, NOTIFIER, PLAN, START

from app.api.deps import get_llm, get_neo4j, get_postgres, get_source_reader
from app.connectors.llm.base import LLMUsageUnavailable
from app.core.config import Settings, get_settings
from app.engine.agent import PLAN_BUDGET, Budget
from app.main import create_app
from app.modules.query.service import query_budgets

QUERY = "/api/v1/query"
SEARCH = "/api/v1/search"


class Api:
    def __init__(self, client: TestClient, world: World) -> None:
        self.client, self.world, self.pool = client, world, world.pool
        self.repo = asyncio.run(world.add("shop", RAILS))
        self.neo4j = SimpleNamespace(driver=world.driver, database=world.database)
        self.postgres = SimpleNamespace(pool=world.pool)
        self.left: int | None = None
        self.llm = SimpleNamespace(model=FakeChatModel(), requests_left=self._requests_left)

    async def _requests_left(self) -> int | None:
        if self.left == -1:
            raise LLMUsageUnavailable("fake")
        return self.left

    def script(self, *script: Script, provider: str = "fake") -> None:
        self.llm.model = FakeChatModel(*script, provider=provider)

    def post(self, **body: Any) -> Any:
        if "conversation_id" not in body:
            body.setdefault("repo_ids", [str(self.repo.repo_id)])
        return self.client.post(QUERY, json={"question": QUESTION, **body})

    def wait(self, query_id: str, *statuses: str) -> dict[str, Any]:
        wanted = statuses or ("completed", "failed", "cancelled")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            body = self.client.get(f"{QUERY}/{query_id}").json()
            if body["status"] in wanted:
                return body
            time.sleep(0.01)
        raise AssertionError("The query did not get there in time")

    def ask(self, *script: Script, provider: str = "fake", **body: Any) -> dict[str, Any]:
        self.script(*script, provider=provider)
        response = self.post(**body)
        assert response.status_code == 202, response.text
        return self.wait(response.json()["query_id"])


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Iterator[Api]:
    monkeypatch.setenv("EMBEDDING_MODEL", MODEL)
    monkeypatch.setenv("QUERY_PLAN_REVIEW_ROUNDS", "0")
    get_settings.cache_clear()
    monkeypatch.setattr(
        "app.engine.retrieval.search.load_embedder", lambda *_args, **_options: WordEmbedder()
    )
    app = create_app()
    with TestClient(app) as client:
        api = Api(client, World())
        app.dependency_overrides |= {
            get_postgres: lambda: api.postgres,
            get_neo4j: lambda: api.neo4j,
            get_llm: lambda: api.llm,
            get_source_reader: lambda: api.world.reader,
        }
        yield api


def _error(response: Any, status: int) -> str:
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert set(error) == {"code", "message", "request_id"}
    return error["message"]


# --- The acceptance case ---


def test_a_conversation_with_a_follow_up_and_a_revised_plan(api: Api) -> None:
    first = api.ask(READ, SUBMIT)
    assert set(first) == {"query_id", "conversation_id", "status", "steps", "result", "error"}
    assert first["status"] == "completed" and first["error"] is None
    assert first["result"]["kind"] == "answer" and first["result"]["citations"][0]["id"] == 1
    assert first["steps"][0].keys() == {"tool", "summary", "duration_ms"}
    chat = {"conversation_id": first["conversation_id"]}

    # Another provider can go on, because the memory is our own text.
    second = api.ask(START, PLAN, provider="other", question="Make its mails urgent", **chat)
    assert second["result"]["kind"] == "plan", second
    assert second["conversation_id"] == first["conversation_id"]
    assert "Job tracks it [E1]" in api.llm.model.requests[0][1][0].text

    third = api.ask(_keep(), question="Rename the plan", **chat)
    (step,) = third["result"]["plan"]["steps"]
    assert third["result"]["plan"]["title"] == "Second version"
    assert (step["files"][0]["path"], step["files"][0]["code"]) == (NOTIFIER, CODE)

    found = api.client.get(f"/api/v1/conversations/{first['conversation_id']}").json()
    assert found["repo_ids"] == [str(api.repo.repo_id)]
    assert [turn["question"] for turn in found["turns"]] == [
        QUESTION,
        "Make its mails urgent",
        "Rename the plan",
    ]
    assert [turn["result"]["usage"]["provider"] for turn in found["turns"]] == [
        "fake",
        "other",
        "fake",
    ]
    assert found["latest_plan"] == {
        "query_id": third["query_id"],
        "plan": third["result"]["plan"],
    }


def test_a_clarification_and_its_reply(api: Api) -> None:
    asked = api.ask(tool_reply(("ask_user", {"questions": [CHOICE]})))
    assert asked["result"]["kind"] == "clarification"
    assert asked["result"]["clarifications"] == [CHOICE]
    chat = asked["conversation_id"]
    ended = api.ask(SUBMIT, question="The model", conversation_id=chat)
    assert ended["result"]["kind"] == "answer"
    assert api.client.get(f"/api/v1/conversations/{chat}").json()["latest_plan"] is None


# --- Refusals ---


@pytest.mark.parametrize(
    "body",
    [
        {"question": ""},
        {"question": "   "},
        {"question": "x" * 4001},
        {"question": "null \0"},
        {"repo_ids": []},
        {"repo_ids": None},
        {"repo_ids": [str(uuid4()) for _ in range(3)]},
        {"repo_ids": ["5b0c5b60-0000-0000-0000-000000000000"] * 2},
        {"mode": "chat"},
        {"focus_paths": ["a"] * 6},
        {"focus_paths": [""]},
        {"focus_paths": ["x" * 501]},
    ],
)
def test_an_invalid_body(api: Api, body: dict[str, Any]) -> None:
    assert _error(api.post(**body), 422) == "Request validation failed"
    assert not api.pool.queries


def test_half_a_character_pair_is_refused(api: Api) -> None:
    content = json.dumps({"question": "half \ud800", "repo_ids": [str(api.repo.repo_id)]})
    headers = {"content-type": "application/json"}
    assert api.client.post(QUERY, content=content, headers=headers).status_code == 422


def test_missing_services_come_before_unknown_ids(api: Api) -> None:
    unknown = {"repo_ids": [str(uuid4())]}
    api.llm.model = None
    assert "LLM is not configured" in _error(api.post(**unknown), 503)
    api.neo4j.driver = None
    assert "Neo4j is not configured" in _error(api.post(**unknown), 503)
    api.postgres.pool = None
    assert "Postgres is not configured" in _error(api.post(**unknown), 503)
    assert "Postgres" in _error(api.client.get(f"{QUERY}/{uuid4()}"), 503)


def test_unknown_ids(api: Api) -> None:
    assert "Repository" in _error(api.post(repo_ids=[str(uuid4())]), 404)
    assert "Conversation" in _error(api.post(conversation_id=str(uuid4())), 404)
    assert "Query" in _error(api.client.get(f"{QUERY}/{uuid4()}"), 404)
    assert "Query" in _error(api.client.post(f"{QUERY}/{uuid4()}/cancel"), 404)
    assert "Conversation" in _error(api.client.get(f"/api/v1/conversations/{uuid4()}"), 404)


def test_a_conversation_keeps_its_repos(api: Api) -> None:
    chat = api.ask(SUBMIT)["conversation_id"]
    other = asyncio.run(api.world.add("web", RAILS))
    message = _error(api.post(conversation_id=chat, repo_ids=[str(other.repo_id)]), 422)
    assert "keeps its repositories" in message
    _error(api.post(conversation_id=chat, repo_ids=[str(uuid4())]), 404)
    assert api.ask(SUBMIT, conversation_id=chat, repo_ids=[str(api.repo.repo_id)])["result"]


def test_a_repo_that_cannot_be_queried_comes_before_the_quota(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.left = 0
    row = api.pool.repositories[api.repo.repo_id]
    row["status"] = "parsing"
    assert "not ready" in _error(api.post(), 409)
    row["status"] = "ready"
    assert "daily LLM quota" in _error(api.post(), 429)
    monkeypatch.setenv("EMBEDDING_MODEL", "another-model")
    get_settings.cache_clear()
    assert "re-ingest" in _error(api.post(), 409)
    assert not api.pool.queries


def test_an_unknown_quota_is_an_outage(api: Api) -> None:
    api.left = -1
    assert "unavailable" in _error(api.post(), 503)


def test_a_database_outage_says_nothing_private(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_args: Any, **_options: Any) -> None:
        raise ServiceUnavailable("secret.example.com")

    monkeypatch.setattr("app.modules.query.service.open_scope", down)
    assert "secret" not in _error(api.post(), 503)
    search = {"query": "job", "repo_ids": [str(api.repo.repo_id)]}
    assert "secret" not in _error(api.client.post(SEARCH, json=search), 503)


def test_one_query_per_conversation_and_a_limit_for_all(api: Api) -> None:
    chat = api.ask(SUBMIT)["conversation_id"]
    api.script(_never)
    running = api.post(conversation_id=chat).json()["query_id"]
    assert "in this conversation" in _error(api.post(conversation_id=chat), 409)
    assert "Too many queries" in _error(api.post(), 429)

    api.wait(running, "running")
    stopped = api.client.post(f"{QUERY}/{running}/cancel")
    assert stopped.status_code == 200 and stopped.json()["status"] == "cancelled"
    # A second cancel changes nothing, and the slot is free again.
    assert api.client.post(f"{QUERY}/{running}/cancel").json()["status"] == "cancelled"
    assert api.ask(SUBMIT, conversation_id=chat)["status"] == "completed"


def test_cancelling_a_finished_query_keeps_its_result(api: Api) -> None:
    ended = api.ask(SUBMIT)
    response = api.client.post(f"{QUERY}/{ended['query_id']}/cancel")
    assert response.status_code == 200 and response.json() == ended


def test_a_failed_query_says_why(api: Api) -> None:
    async def fail() -> Any:
        api.pool.repositories[api.repo.repo_id]["last_ingested_at"] = datetime.now(UTC)
        return SUBMIT

    ended = api.ask(fail)
    assert ended["status"] == "failed" and "changed during the query" in ended["error"]
    assert ended["result"] is None


# --- Search ---


def test_search(api: Api) -> None:
    body = {"query": "publish a job", "repo_ids": [str(api.repo.repo_id)], "limit": 3}
    found = api.client.post(SEARCH, json=body).json()
    assert found["vectors_used"] and 0 < len(found["hits"]) <= 3
    hit = found["hits"][0]
    assert hit["repo_id"] == str(api.repo.repo_id) and hit["preview"] and hit["signals"]
    models = {**body, "path": "app/models", "kinds": ["Class"]}
    hits = api.client.post(SEARCH, json=models).json()["hits"]
    assert hits and all(x["path"].startswith("app/models/") for x in hits)
    # Search needs no model and no quota.
    api.llm.model = None
    assert api.client.post(SEARCH, json=body).status_code == 200


@pytest.mark.parametrize(
    "change",
    [{"query": " "}, {"query": "x" * 501}, {"kinds": ["Table"]}, {"kinds": []}, {"limit": 51}],
)
def test_an_invalid_search(api: Api, change: dict[str, Any]) -> None:
    body = {"query": "job", "repo_ids": [str(api.repo.repo_id)], **change}
    assert api.client.post(SEARCH, json=body).status_code == 422


def test_search_refusals(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"query": "job", "repo_ids": [str(uuid4())]}
    _error(api.client.post(SEARCH, json=body), 404)

    real = api.world.reader.catalog

    async def ingest_meanwhile(repo: Any) -> Any:
        api.pool.repositories[api.repo.repo_id]["last_ingested_at"] = datetime.now(UTC)
        return await real(repo)

    monkeypatch.setattr(api.world.reader, "catalog", ingest_meanwhile)
    body["repo_ids"] = [str(api.repo.repo_id)]
    assert "changed" in _error(api.client.post(SEARCH, json=body), 409)
    api.neo4j.driver = None
    _error(api.client.post(SEARCH, json=body), 503)


# --- Settings ---


def test_the_limits_come_from_the_settings() -> None:
    assert query_budgets(Settings()) == (Budget(), PLAN_BUDGET)
    changed = Settings(query_answer_max_requests=12, query_plan_max_seconds="")
    answer, plan = query_budgets(changed)
    assert answer.requests == 12 and plan.seconds == 300.0
