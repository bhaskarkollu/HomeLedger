"""Redis async client (cache, SSE pub/sub, crawl streams)."""

from redis.asyncio import Redis as AsyncRedis

from app.core.config import Settings


class RedisClient:
    def __init__(self, settings: Settings) -> None:
        self.client: AsyncRedis = AsyncRedis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=settings.health_timeout_s,
            socket_timeout=settings.health_timeout_s,
        )

    async def ping(self) -> None:
        await self.client.ping()

    async def close(self) -> None:
        await self.client.aclose()
