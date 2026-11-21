from fastapi import APIRouter

from app.api.v1.health import router as health_router
from app.api.v1.repositories import router as repository_router
from app.api.v1.search import router as search_router
from app.api.v1.symbols import router as symbols_router

api_v1_router = APIRouter(prefix="/api/v1")
api_v1_router.include_router(health_router)
api_v1_router.include_router(repository_router)
api_v1_router.include_router(search_router)
api_v1_router.include_router(symbols_router)
