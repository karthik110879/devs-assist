from fastapi import Request

from app.connectors.registry import ConnectorRegistry


def get_registry(request: Request) -> ConnectorRegistry:
    return request.app.state.registry
