"""PostgreSQL async engine and small query helpers (SQLAlchemy 2 Core + asyncpg)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import Settings


class Base(DeclarativeBase):
    """Declarative base; schema is managed by hand-written Alembic migrations."""


class Postgres:
    def __init__(self, settings: Settings) -> None:
        self.engine: AsyncEngine = create_async_engine(
            settings.postgres_dsn,
            pool_pre_ping=True,
            pool_size=10,
            max_overflow=10,
            connect_args={"timeout": max(settings.health_timeout_s, 5)},
        )
        self.sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False)

    async def ping(self) -> None:
        async with self.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    @asynccontextmanager
    async def tx(self) -> AsyncIterator[AsyncConnection]:
        """A connection inside one transaction (commits on success, rolls back on error)."""
        async with self.engine.begin() as conn:
            yield conn

    async def all(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        """Run one statement in its own transaction (so INSERT/UPDATE ... RETURNING commits)."""
        async with self.engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return [dict(r._mapping) for r in result]

    async def one(self, sql: str, **params: Any) -> dict[str, Any] | None:
        rows = await self.all(sql, **params)
        return rows[0] if rows else None

    async def execute(self, sql: str, **params: Any) -> int:
        async with self.engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return result.rowcount or 0

    async def close(self) -> None:
        await self.engine.dispose()


async def q_all(conn: AsyncConnection, sql: str, **params: Any) -> list[dict[str, Any]]:
    result = await conn.execute(text(sql), params)
    return [dict(r._mapping) for r in result]


async def q_exec(conn: AsyncConnection, sql: str, **params: Any) -> None:
    await conn.execute(text(sql), params)
