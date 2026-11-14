import asyncio
import os
from typing import Literal

import httpx
from fastapi import APIRouter, Response, status
from pydantic import BaseModel
from redis.asyncio import from_url as redis_from_url
from sqlalchemy import text

from app.core.config import Settings, get_settings
from app.db.session import get_engine

router = APIRouter(tags=["health"])


class ComponentStatus(BaseModel):
    status: Literal["ok", "error"]
    detail: str | None = None


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    environment: str
    components: dict[str, ComponentStatus]


async def check_postgres() -> ComponentStatus:
    """Verify PostgreSQL connectivity via a lightweight SELECT 1 query."""
    try:
        async with get_engine().connect() as conn:
            await conn.execute(text("SELECT 1"))
        return ComponentStatus(status="ok")
    except Exception as exc:
        return ComponentStatus(status="error", detail=type(exc).__name__)


async def check_qdrant(settings: Settings) -> ComponentStatus:
    """Verify Qdrant HTTP health endpoint."""
    headers = {"api-key": settings.qdrant_api_key} if settings.qdrant_api_key else {}
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(f"{settings.qdrant_url.rstrip('/')}/healthz", headers=headers)
            if resp.status_code == 200:
                return ComponentStatus(status="ok")
            return ComponentStatus(status="error", detail=f"HTTP {resp.status_code}")
    except Exception as exc:
        return ComponentStatus(status="error", detail=type(exc).__name__)


async def check_redis(settings: Settings) -> ComponentStatus:
    """Verify Redis connectivity via PING."""
    client = redis_from_url(settings.redis_url, socket_connect_timeout=3.0, socket_timeout=3.0)
    try:
        await client.ping()  # type: ignore[misc]
        return ComponentStatus(status="ok")
    except Exception as exc:
        return ComponentStatus(status="error", detail=type(exc).__name__)
    finally:
        await client.aclose()


async def check_snapshot_storage(settings: Settings) -> ComponentStatus:
    """Verify shared snapshot directory exists and is readable."""
    storage_dir = settings.repo_storage_dir
    if not storage_dir.exists():
        return ComponentStatus(status="error", detail="directory_missing")
    if not storage_dir.is_dir():
        return ComponentStatus(status="error", detail="not_a_directory")
    if not os.access(storage_dir, os.R_OK):
        return ComponentStatus(status="error", detail="not_readable")
    return ComponentStatus(status="ok")


@router.get("/health", response_model=HealthResponse)
async def get_health(response: Response) -> HealthResponse:
    """Return infrastructure readiness across PostgreSQL, Qdrant, Redis, and snapshot volume."""
    settings = get_settings()
    pg_res, qdrant_res, redis_res, storage_res = await asyncio.gather(
        check_postgres(),
        check_qdrant(settings),
        check_redis(settings),
        check_snapshot_storage(settings),
    )
    components = {
        "postgres": pg_res,
        "qdrant": qdrant_res,
        "redis": redis_res,
        "snapshot_storage": storage_res,
    }
    all_ok = all(item.status == "ok" for item in components.values())
    if not all_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return HealthResponse(
        status="ok" if all_ok else "degraded",
        version=settings.app_version,
        environment=settings.app_env,
        components=components,
    )
