"""Liveness and readiness checks."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Literal

from fastapi import APIRouter, Response, status
from pydantic import BaseModel

from app.core.deps import MongoDep, PostgresDep, RedisDep, SettingsDep

router = APIRouter(prefix="/health", tags=["Meta"])


class Live(BaseModel):
    status: Literal["ok"] = "ok"


class DependencyStatus(BaseModel):
    name: str
    ok: bool
    latency_ms: float | None = None
    error: str | None = None


class Ready(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    dependencies: list[DependencyStatus]


async def _check(
    name: str, probe: Callable[[], Awaitable[None]], limit_s: float
) -> DependencyStatus:
    start = time.perf_counter()
    try:
        await asyncio.wait_for(probe(), timeout=limit_s)
        return DependencyStatus(
            name=name, ok=True, latency_ms=round((time.perf_counter() - start) * 1000, 1)
        )
    except Exception as exc:  # noqa: BLE001 - report any failure as unhealthy
        return DependencyStatus(name=name, ok=False, error=type(exc).__name__)


@router.get(
    "/live",
    response_model=Live,
    summary="Liveness",
    description="Returns 200 while the process is up. Does not touch any dependency. "
    "Used by the Docker health check.",
)
async def live() -> Live:
    return Live()


@router.get(
    "",
    response_model=Ready,
    summary="Readiness",
    description="Pings MongoDB, PostgreSQL and Redis in parallel. "
    "Returns 200 when all are reachable, 503 otherwise.",
    responses={503: {"description": "One or more dependencies are unreachable"}},
)
async def ready(
    response: Response,
    settings: SettingsDep,
    mongo: MongoDep,
    postgres: PostgresDep,
    redis: RedisDep,
) -> Ready:
    from app import __version__

    timeout = settings.health_timeout_s
    results = await asyncio.gather(
        _check("mongodb", mongo.ping, timeout),
        _check("postgres", postgres.ping, timeout),
        _check("redis", redis.ping, timeout),
    )
    healthy = all(r.ok for r in results)
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return Ready(status="ok" if healthy else "degraded", version=__version__, dependencies=results)
