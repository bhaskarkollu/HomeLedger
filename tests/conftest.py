"""Test fixtures.

Unit tests need nothing running. Integration tests (marked `integration`) need PostgreSQL and
Redis: set TEST_POSTGRES_DSN / TEST_REDIS_URL, or run `docker compose up -d postgres redis`.
MongoDB is replaced by mongomock-motor; GridFS by an in-memory file store; background jobs run
inline so a test can follow a receipt from upload to purchase in one request cycle.
"""

import asyncio
import os
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.context import Ctx
from app.core.deps import get_mongo, get_postgres, get_redis
from app.db.files import MemoryFileStore
from app.db.mongo import Mongo
from app.db.postgres import Postgres
from app.db.redis import RedisClient
from app.main import attach_ctx, create_app

PG_DSN = os.environ.get(
    "TEST_POSTGRES_DSN", "postgresql+asyncpg://hl@localhost:5432/homeledger_test"
)
REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/14")
CRAWL_REDIS_URL = os.environ.get("TEST_CRAWL_REDIS_URL", "redis://localhost:6379/15")

TABLES = [
    "alerts",
    "price_observations",
    "event_items",
    "tracked_items",
    "events",
    "policies",
    "card_transactions",
    "card_statements",
    "spend_ledger",
    "market_offers",
    "incoming_cycles",
    "incoming_payments",
]


class FakeStore:
    def __init__(self, healthy: bool = True) -> None:
        self.healthy = healthy

    async def ping(self) -> None:
        if not self.healthy:
            raise ConnectionError("down")


class InlineJobs:
    """Runs background jobs immediately instead of sending them to Celery."""

    def __init__(self) -> None:
        self.ctx: Ctx | None = None
        self.calls: list[tuple[str, tuple]] = []

    async def enqueue(self, name: str, *args: Any) -> str:
        from app.services import alerts, crawl, incoming, market, notify, receipts, statements

        self.calls.append((name, args))
        handlers = {
            "ocr.parse_receipt": receipts.process,
            "ocr.import_statement": statements.process,
            "crawl.dispatch_due": crawl.dispatch_due,
            "crawl.ingest_results": crawl.ingest_results,
            "crawl.reminders": alerts.daily_reminders,
            "crawl.dispatch_deal_feeds": crawl.dispatch_deal_feeds,
            "notify.market_search": market.dispatch,
            "notify.deliver_alerts": notify.deliver_alerts,
            "notify.incoming_payments": incoming.process,
        }
        if name in handlers and self.ctx is not None:
            await handlers[name](self.ctx, *args)
        return f"inline-{len(self.calls)}"


@pytest.fixture
def settings() -> Settings:
    return Settings(
        environment="test",
        log_json=False,
        log_level="WARNING",
        health_timeout_s=0.5,
        secret_key="test-secret-key-0123456789abcdef",
        postgres_dsn=PG_DSN,
        redis_url=REDIS_URL,
        crawl_redis_url=CRAWL_REDIS_URL,
        login_rate_per_min=1000,
        min_password_length=8,
    )


# ----- unit-level app (no databases) --------------------------------------------


def build_app(settings: Settings, mongo_ok: bool = True, pg_ok: bool = True, redis_ok: bool = True):
    app = create_app(settings)
    app.dependency_overrides[get_mongo] = lambda: FakeStore(mongo_ok)
    app.dependency_overrides[get_postgres] = lambda: FakeStore(pg_ok)
    app.dependency_overrides[get_redis] = lambda: FakeStore(redis_ok)
    return app


@pytest.fixture
async def client(settings: Settings) -> AsyncIterator[AsyncClient]:
    app = build_app(settings)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest.fixture
async def degraded_client(settings: Settings) -> AsyncIterator[AsyncClient]:
    app = build_app(settings, pg_ok=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


# ----- integration (real Postgres + Redis, mock Mongo) --------------------------

_schema_ready = False


async def _prepare_schema(dsn: str) -> None:
    global _schema_ready
    if _schema_ready:
        return
    import asyncpg

    plain = dsn.replace("postgresql+asyncpg://", "postgresql://")
    base, dbname = plain.rsplit("/", 1)
    admin = await asyncpg.connect(base + "/postgres")
    exists = await admin.fetchval("SELECT 1 FROM pg_database WHERE datname=$1", dbname)
    if not exists:
        await admin.execute(f'CREATE DATABASE "{dbname}"')
    await admin.close()
    from alembic import command
    from alembic.config import Config

    cfg = Config(os.path.join(os.path.dirname(__file__), "..", "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(os.path.dirname(__file__), "..", "alembic"))
    os.environ["POSTGRES_DSN"] = dsn
    from app.core.config import get_settings

    get_settings.cache_clear()
    await asyncio.to_thread(command.upgrade, cfg, "head")
    _schema_ready = True


@pytest.fixture
async def ctx(settings: Settings) -> AsyncIterator[Ctx]:
    from mongomock_motor import AsyncMongoMockClient

    try:
        await _prepare_schema(settings.postgres_dsn)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL not available for integration tests: {exc}")
    jobs = InlineJobs()
    mongo = Mongo(settings, client=AsyncMongoMockClient(tz_aware=True))
    c = Ctx(
        settings=settings,
        mongo=mongo,
        postgres=Postgres(settings),
        redis=RedisClient(settings),
        crawl_redis=RedisClient(settings.model_copy(update={"redis_url": CRAWL_REDIS_URL})),
        files=MemoryFileStore(),
        jobs=jobs,
    )
    jobs.ctx = c
    try:
        await c.redis.ping()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Redis not available for integration tests: {exc}")
    await c.redis.client.flushdb()
    await c.crawl_redis.client.flushdb()
    await c.pg.execute("TRUNCATE " + ", ".join(TABLES) + " CASCADE")
    from app.db.indexes import ensure_mongo_indexes
    from app.services.app_config import ensure_config

    await ensure_mongo_indexes(c.db)
    await ensure_config(c.db)
    yield c
    await c.postgres.close()
    await c.redis.close()
    await c.crawl_redis.close()


@pytest.fixture
async def app_client(ctx: Ctx) -> AsyncIterator[AsyncClient]:
    app = create_app(ctx.settings)
    attach_ctx(app, ctx)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False
    ) as ac:
        yield ac


async def register(
    client: AsyncClient, username: str = "alex", password: str = "password123", **extra: Any
) -> dict:
    r = await client.post(
        "/api/v1/auth/register",
        json={
            "username": username,
            "email": f"{username}@example.com",
            "password": password,
            "name": extra.pop("name", username.title() + " Tester"),
            **extra,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture
async def auth(app_client: AsyncClient) -> dict[str, str]:
    tokens = await register(app_client)
    app_client.cookies.clear()
    return {"Authorization": f"Bearer {tokens['access_token']}"}
