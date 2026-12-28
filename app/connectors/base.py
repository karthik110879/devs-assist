from abc import ABC, abstractmethod


class ConnectorNotConfigured(Exception):
    """Raised by ping() when the connector has no credentials."""


class Connector(ABC):
    name: str

    @abstractmethod
    async def connect(self) -> None:
        """Create clients. Must not require the remote service to be reachable."""

    @abstractmethod
    async def close(self) -> None:
        """Release clients. Safe to call when connect() never succeeded."""

    @abstractmethod
    async def ping(self) -> None:
        """Raise on failure. Raise ConnectorNotConfigured when credentials are missing."""
