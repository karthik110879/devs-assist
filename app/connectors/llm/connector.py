import asyncio
import logging
import time
from collections.abc import Callable

from app.connectors.base import Connector, ConnectorNotConfigured
from app.connectors.llm.base import ChatModel, LLMError, LLMTimeout
from app.connectors.llm.factory import create_chat_model
from app.connectors.llm.limits import LimitedModel
from app.connectors.postgres import PostgresConnector
from app.core.config import Settings

logger = logging.getLogger(__name__)

_LOOKUP_TIMEOUT_SECONDS = 30
_SUCCESS_TTL_SECONDS = 300.0
_FAILURE_TTL_SECONDS = 30.0


class LLMConnector(Connector):
    name = "llm"

    def __init__(
        self,
        settings: Settings,
        postgres: PostgresConnector,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._postgres = postgres
        self._clock = clock
        self._model: LimitedModel | None = None
        self._lookup: asyncio.Task[LLMError | None] | None = None
        self._lookup_expires = 0.0

    @property
    def model(self) -> ChatModel | None:
        return self._model

    async def requests_left(self) -> int | None:
        """How many requests today's limit still allows, or None if there is no limit."""
        return await self._model.requests_left() if self._model is not None else None

    async def connect(self) -> None:
        if not self._settings.llm_configured:
            logger.info("LLM is not configured; skipping client setup")
            return
        self._model = create_chat_model(self._settings, pool=lambda: self._postgres.pool)
        logger.info("LLM client created for %s %s", self._model.provider, self._model.model)

    async def close(self) -> None:
        if self._lookup is not None:
            self._lookup.cancel()
            self._lookup = None
        if self._model is None:
            return
        await self._model.close()
        self._model = None
        logger.info("LLM client closed")

    async def ping(self) -> None:
        """Check the key and model name from cached metadata. Does not prove quota is left."""
        if not self._settings.llm_configured:
            raise ConnectorNotConfigured
        if self._model is None:
            raise RuntimeError("LLM client is not available")
        if self._lookup is None or (self._lookup.done() and self._clock() >= self._lookup_expires):
            self._lookup = asyncio.create_task(self._look_up(self._model))
        # Shielded, so a lookup slower than the health timeout still finishes for the next check.
        error = await asyncio.shield(self._lookup)
        if error is not None:
            raise error.with_traceback(None)

    async def _look_up(self, model: LimitedModel) -> LLMError | None:
        error: LLMError | None = None
        try:
            async with asyncio.timeout(_LOOKUP_TIMEOUT_SECONDS):
                await model.check()
        except TimeoutError:
            error = LLMTimeout(model.provider, code="timeout")
        except LLMError as failure:
            error = failure
        ttl = _SUCCESS_TTL_SECONDS if error is None else _FAILURE_TTL_SECONDS
        self._lookup_expires = self._clock() + ttl
        return error
