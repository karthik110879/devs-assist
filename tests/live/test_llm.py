"""One tool round trip on the model configured in `.env`. Run with `pytest -m live_llm`.

This spends quota: two requests, plus any retries. They count toward the app's daily limit when
Postgres is configured.
"""

import asyncio
from pathlib import Path

import pytest

from app.connectors.llm.base import Tool, ToolResult, ToolResultsMessage, UserMessage
from app.connectors.llm.connector import LLMConnector
from app.connectors.postgres import PostgresConnector
from app.core.config import Settings
from app.engine.store.schema import ensure_schema

pytestmark = pytest.mark.live_llm

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"

OWNER_LOOKUP = Tool(
    name="find_owner",
    description="Return the team that owns a source file.",
    parameters={
        "type": "object",
        "properties": {"path": {"type": "string", "description": "Repo-relative path"}},
        "required": ["path"],
    },
)
SYSTEM = "Use the tools to answer. Never guess an owner."


def test_tool_round_trip() -> None:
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
            await connector.ping()
            model = connector.model
            assert model is not None

            question = UserMessage("Which team owns app/models/user.rb?")
            first = await model.complete(SYSTEM, [question], [OWNER_LOOKUP])
            print(f"first: {first.finish_reason} {first.usage}")
            assert first.finish_reason == "tool_calls"
            for call in first.message.tool_calls:
                assert call.name == "find_owner"
                assert call.error is None
                assert "user.rb" in call.arguments["path"]

            results = ToolResultsMessage(
                tuple(
                    ToolResult(call.id, call.name, "team-heliotrope")
                    for call in first.message.tool_calls
                )
            )
            second = await model.complete(
                SYSTEM, [question, first.message, results], [OWNER_LOOKUP]
            )
            print(f"second: {second.finish_reason} {second.usage}")
            assert second.finish_reason == "stop"
            assert "heliotrope" in second.message.text.lower()
            assert second.usage.input_tokens > first.usage.input_tokens
            assert first.usage.output_tokens >= first.usage.reasoning_tokens
        finally:
            await connector.close()
            await postgres.close()

    asyncio.run(run())
