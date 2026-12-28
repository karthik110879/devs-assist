from typing import Literal

from pydantic import BaseModel


class LiveResponse(BaseModel):
    status: Literal["ok"]
    service: str


class ConnectorCheck(BaseModel):
    status: Literal["ok", "not_configured", "failed"]
    detail: str


class ReadyResponse(BaseModel):
    status: Literal["ok", "unavailable"]
    service: str
    checks: dict[str, ConnectorCheck]
