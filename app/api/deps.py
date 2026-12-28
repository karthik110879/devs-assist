from typing import cast

from fastapi import Request

from app.connectors.postgres import PostgresConnector
from app.connectors.registry import ConnectorRegistry


def get_registry(request: Request) -> ConnectorRegistry:
    return request.app.state.registry


def get_postgres(request: Request) -> PostgresConnector:
    return cast(PostgresConnector, get_registry(request).get("postgres"))
