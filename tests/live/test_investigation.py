"""Real questions about the Rails fixture, on the model in `.env`. Run with `pytest -m live_llm`.

This spends quota: up to 5 requests per question and 8 for the plan, plus any retries. The repo is
on the fakes, so only the model is real, and only fixture code is sent to it.
"""

import asyncio
from pathlib import Path

import pytest
from retrieval_world import World, fixture_files

from app.connectors.llm.connector import LLMConnector
from app.connectors.postgres import PostgresConnector
from app.core.config import Settings
from app.engine.agent import Answer, Investigation
from app.engine.store.schema import ensure_schema

pytestmark = pytest.mark.live_llm

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
FLOW_QUESTION = "What happens when someone publishes a job, from the route to the model?"
CHANGE = "Let Notifier.call take an urgent flag, and set it when a job is created."
MISSING_FEATURE = "How does this app charge a customer's credit card?"


def test_a_flow_question() -> None:
    answer = _ask(FLOW_QUESTION)
    assert answer.kind == "answer" and "publish" in answer.text
    assert answer.citations and "[1]" in answer.text and "[E" not in answer.text


def test_an_unanswerable_question() -> None:
    assert _ask(MISSING_FEATURE).kind == "not_found"


def test_a_plan() -> None:
    answer = _ask(CHANGE)
    assert answer.kind == "plan" and answer.plan is not None
    paths = {file.path for step in answer.plan.steps for file in step.files}
    assert {"app/services/notifier.rb", "app/controllers/jobs_controller.rb"} <= paths
    assert answer.citations and "[E" not in answer.text


def _ask(question: str) -> Answer:
    settings = Settings(_env_file=ENV_FILE)
    if not settings.llm_configured:
        pytest.skip("No LLM key and model in .env")
    if not settings.postgres_configured:
        settings = settings.model_copy(update={"llm_requests_per_day": 0})

    async def run() -> Answer:
        postgres = PostgresConnector(settings)
        connector = LLMConnector(settings, postgres)
        await postgres.connect()
        await connector.connect()
        try:
            if postgres.pool is not None:
                await ensure_schema(postgres.pool)
            assert connector.model is not None
            world = World()
            toolbox = world.toolbox(await world.add("board", fixture_files("rails_app")))
            investigation = Investigation(
                question, toolbox, connector.model, allow_clarification=False
            )
            ending = await investigation.run()
            print(investigation.usage)
            for step in investigation.steps:
                print(f"{step.duration_ms:>6} ms  {step.summary}")
            print(ending)

            assert isinstance(ending, Answer)
            return ending
        finally:
            await connector.close()
            await postgres.close()

    return asyncio.run(run())
