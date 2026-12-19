"""Run an async service function from a (sync) Celery task with fresh clients."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from app.core.context import Ctx, worker_ctx

T = TypeVar("T")


def run(fn: Callable[..., Awaitable[T]], *args: Any) -> T:
    async def _main() -> T:
        async with worker_ctx() as ctx:
            return await fn(ctx, *args)

    return asyncio.run(_main())


def jsonable(value: Any) -> Any:
    """Celery results must be JSON: stringify Decimals, dates and ids."""
    from datetime import date, datetime
    from decimal import Decimal
    from uuid import UUID

    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(v) for v in value]
    if isinstance(value, Decimal | UUID):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


__all__ = ["Ctx", "jsonable", "run"]
