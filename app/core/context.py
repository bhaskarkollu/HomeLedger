"""Shared runtime context passed to services and background jobs."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol

from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.config import Settings, get_settings
from app.db.files import FileStore, GridFSStore
from app.db.mongo import Mongo
from app.db.postgres import Postgres
from app.db.redis import RedisClient


class JobQueue(Protocol):
    async def enqueue(self, name: str, *args: Any) -> str: ...


@dataclass
class Ctx:
    settings: Settings
    mongo: Mongo
    postgres: Postgres
    redis: RedisClient
    crawl_redis: RedisClient
    files: FileStore
    jobs: JobQueue

    @property
    def db(self) -> AsyncIOMotorDatabase:
        return self.mongo.db

    @property
    def pg(self) -> Postgres:
        return self.postgres


class CeleryQueue:
    async def enqueue(self, name: str, *args: Any) -> str:
        from app.workers.celery_app import celery

        queue = "ocr" if name.startswith("ocr.") else "crawl"
        result = celery.send_task(name, args=list(args), queue=queue)
        return result.id


def build_ctx(settings: Settings | None = None) -> Ctx:
    settings = settings or get_settings()
    mongo = Mongo(settings)
    crawl_settings = settings.model_copy(update={"redis_url": settings.crawl_redis_url})
    return Ctx(
        settings=settings,
        mongo=mongo,
        postgres=Postgres(settings),
        redis=RedisClient(settings),
        crawl_redis=RedisClient(crawl_settings),
        files=GridFSStore(mongo.db),
        jobs=CeleryQueue(),
    )


async def close_ctx(ctx: Ctx) -> None:
    ctx.mongo.close()
    await ctx.postgres.close()
    await ctx.redis.close()
    await ctx.crawl_redis.close()


@asynccontextmanager
async def worker_ctx() -> AsyncIterator[Ctx]:
    """Fresh clients per task run (Celery tasks run each job in its own event loop)."""
    ctx = build_ctx()
    try:
        yield ctx
    finally:
        await close_ctx(ctx)
