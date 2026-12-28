from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from app.api.deps import get_registry
from app.connectors.registry import ConnectorRegistry
from app.core.config import Settings, get_settings
from app.modules.health.schemas import LiveResponse, ReadyResponse
from app.modules.health.service import live_status, ready_status

router = APIRouter(prefix="/health", tags=["health"])


@router.get("/live", response_model=LiveResponse)
async def live(settings: Annotated[Settings, Depends(get_settings)]) -> LiveResponse:
    return live_status(settings)


@router.get(
    "/ready",
    response_model=ReadyResponse,
    responses={503: {"model": ReadyResponse}},
)
async def ready(
    registry: Annotated[ConnectorRegistry, Depends(get_registry)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> JSONResponse:
    body = await ready_status(registry, settings)
    status_code = 200 if body.status == "ok" else 503
    return JSONResponse(status_code=status_code, content=body.model_dump())
