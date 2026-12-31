from fastapi import APIRouter

from app.modules.health.router import router as health_router
from app.modules.ingest.router import router as ingest_router
from app.modules.query.router import router as query_router

api_router = APIRouter()
api_router.include_router(health_router)
api_router.include_router(ingest_router)
api_router.include_router(query_router)
