import logging

import asyncpg
from asyncpg import Pool

from app.connectors.base import Connector, ConnectorNotConfigured
from app.core.config import Settings

logger = logging.getLogger(__name__)


class PostgresConnector(Connector):
    name = "postgres"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._pool: Pool | None = None

    @property
    def pool(self) -> Pool | None:
        return self._pool

    async def connect(self) -> None:
        if not self._settings.postgres_configured:
            logger.info("Postgres is not configured; skipping pool setup")
            return

        host = self._settings.postgres_host
        database = self._settings.postgres_db
        user = self._settings.postgres_user
        password = self._settings.postgres_password
        if host is None or database is None or user is None or password is None:
            logger.info("Postgres is not configured; skipping pool setup")
            return

        try:
            self._pool = await asyncpg.create_pool(
                host=host,
                port=self._settings.postgres_port,
                database=database,
                user=user,
                password=password.get_secret_value(),
                min_size=0,
                max_size=5,
            )
            logger.info("Postgres pool created")
        except Exception:
            self._pool = None
            logger.exception("Failed to create Postgres pool")

    async def close(self) -> None:
        if self._pool is None:
            return
        await self._pool.close()
        self._pool = None
        logger.info("Postgres pool closed")

    async def ping(self) -> None:
        if not self._settings.postgres_configured:
            raise ConnectorNotConfigured
        if self._pool is None:
            raise RuntimeError("Postgres pool is not available")
        async with self._pool.acquire() as connection:
            await connection.execute("SELECT 1")
