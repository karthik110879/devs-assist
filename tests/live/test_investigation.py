"""One real question about the Rails fixture, on the model in `.env`. Run with `pytest -m live_llm`.

This spends quota: up to 5 requests, plus any retries. The repo is on the fakes, so only the model
is real, and only fixture code is sent to it.
"""

import asyncio
from pathlib import Path

import pytest
from retrieval_world import World, fixture_files

from app.connectors.llm.connector import LLMConnector
from app.connectors.postgres import PostgresConnector
from app.core.config import Settings
from app.engine.agent import Draft, Investigation
from app.engine.store.schema import ensure_schema

pytestmark = pytest.mark.live_llm

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
QUESTION = "What happens when someone publishes a job, from the route to the model?"


def test_a_flow_question() -> None:
    settings = Settings(_env_file=ENV_FILE)
    if not settings.llm_configured:
        pytest.skip("No LLM key and model in .env")
    if not settings.postgres_configured:
        settings = settings.model_copy(update={"llm_requests_per_day": 0})

    async def run() -> None:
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
                QUESTION, toolbox, connector.model, allow_clarification=False
            )
            ending = await investigation.run()
            print(investigation.usage)
            for step in investigation.steps:
                print(f"{step.duration_ms:>6} ms  {step.summary}")
            print(ending)

            assert isinstance(ending, Draft) and ending.kind == "answer"
            assert "publish" in ending.text and "[E" in ending.text
        finally:
            await connector.close()
            await postgres.close()

    asyncio.run(run())
