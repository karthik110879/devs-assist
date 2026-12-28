from app.connectors.base import Connector, ConnectorNotConfigured


class FakeConnector(Connector):
    def __init__(self, *, ok: bool, configured: bool = True, name: str = "fake") -> None:
        self.name = name
        self._ok = ok
        self._configured = configured

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def ping(self) -> None:
        if not self._configured:
            raise ConnectorNotConfigured
        if not self._ok:
            raise RuntimeError("fake connector failed")
