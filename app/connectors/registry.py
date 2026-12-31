import asyncio
import logging

from app.connectors.base import Connector, ConnectorNotConfigured
from app.connectors.llm.connector import LLMConnector
from app.connectors.neo4j import Neo4jConnector
from app.connectors.postgres import PostgresConnector
from app.core.config import Settings

logger = logging.getLogger(__name__)


class ConnectorRegistry:
    def __init__(self) -> None:
        self._connectors: dict[str, Connector] = {}

    def register(self, connector: Connector) -> None:
        self._connectors[connector.name] = connector

    def get(self, name: str) -> Connector:
        return self._connectors[name]

    async def start(self) -> None:
        for connector in self._connectors.values():
            try:
                await connector.connect()
            except Exception:
                logger.exception("Failed to start connector %s", connector.name)

    async def stop(self) -> None:
        for connector in self._connectors.values():
            try:
                await connector.close()
            except Exception:
                logger.exception("Failed to stop connector %s", connector.name)

    async def check(self, timeout: float) -> dict[str, dict[str, str]]:
        results: dict[str, dict[str, str]] = {}
        for name, connector in self._connectors.items():
            results[name] = await self._check_one(connector, timeout)
        return results

    async def _check_one(self, connector: Connector, timeout: float) -> dict[str, str]:
        try:
            await asyncio.wait_for(connector.ping(), timeout=timeout)
        except ConnectorNotConfigured:
            return {"status": "not_configured", "detail": "not_configured"}
        except TimeoutError:
            logger.warning("Connector %s ping timed out", connector.name)
            return {"status": "failed", "detail": "timed out"}
        except Exception:
            logger.exception("Connector %s ping failed", connector.name)
            return {"status": "failed", "detail": "unavailable"}
        return {"status": "ok", "detail": "ok"}


def build_registry(settings: Settings) -> ConnectorRegistry:
    registry = ConnectorRegistry()
    registry.register(Neo4jConnector(settings))
    postgres = PostgresConnector(settings)
    registry.register(postgres)
    registry.register(LLMConnector(settings, postgres))
    return registry
