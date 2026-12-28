import logging

from neo4j import AsyncDriver, AsyncGraphDatabase

from app.connectors.base import Connector, ConnectorNotConfigured
from app.connectors.tls import build_ssl_context, verified_driver_uri
from app.core.config import Settings

logger = logging.getLogger(__name__)


class Neo4jConnector(Connector):
    name = "neo4j"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._driver: AsyncDriver | None = None

    @property
    def driver(self) -> AsyncDriver | None:
        return self._driver

    @property
    def database(self) -> str:
        return self._settings.neo4j_database

    async def connect(self) -> None:
        if not self._settings.neo4j_configured:
            logger.info("Neo4j is not configured; skipping driver setup")
            return

        uri = self._settings.neo4j_uri
        username = self._settings.neo4j_username
        password = self._settings.neo4j_password
        if uri is None or username is None or password is None:
            logger.info("Neo4j is not configured; skipping driver setup")
            return

        try:
            driver_uri, use_custom_tls = verified_driver_uri(uri)
            driver_kwargs: dict[str, object] = {
                "auth": (username, password.get_secret_value()),
            }
            if use_custom_tls:
                driver_kwargs["encrypted"] = True
                driver_kwargs["ssl_context"] = build_ssl_context(
                    self._settings.neo4j_tls_ca_file
                )
            self._driver = AsyncGraphDatabase.driver(driver_uri, **driver_kwargs)
            logger.info("Neo4j driver created")
        except Exception:
            self._driver = None
            logger.exception("Failed to create Neo4j driver")

    async def close(self) -> None:
        if self._driver is None:
            return
        await self._driver.close()
        self._driver = None
        logger.info("Neo4j driver closed")

    async def ping(self) -> None:
        if not self._settings.neo4j_configured:
            raise ConnectorNotConfigured
        if self._driver is None:
            raise RuntimeError("Neo4j driver is not available")
        async with self._driver.session(database=self._settings.neo4j_database) as session:
            result = await session.run("RETURN 1 AS ok")
            await result.consume()
