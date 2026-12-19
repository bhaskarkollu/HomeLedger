"""Crawl queue (I/O, threads): dispatch jobs to the sandbox, ingest results, reminders.

This worker never contacts retailers; all fetching happens in the isolated crawler sandbox.
"""

import structlog

from app.workers.celery_app import celery
from app.workers.runner import run

log = structlog.get_logger("worker.crawl")


@celery.task(name="crawl.ping")
def ping() -> str:
    log.info("heartbeat", queue="crawl")
    return "pong"


@celery.task(name="crawl.dispatch_due")
def dispatch_due() -> int:
    from app.services import crawl

    return run(crawl.dispatch_due)


@celery.task(name="crawl.dispatch_deal_feeds")
def dispatch_deal_feeds() -> int:
    from app.services import crawl

    return run(crawl.dispatch_deal_feeds)


@celery.task(name="crawl.ingest_results")
def ingest_results() -> int:
    from app.services import crawl

    async def _drain(ctx) -> int:
        total = 0
        for _ in range(20):  # up to 20 batches per run, then let beat schedule the next run
            handled = await crawl.ingest_results(ctx, max_messages=500, block_ms=500)
            total += handled
            if handled == 0:
                break
        return total

    return run(_drain)


@celery.task(name="crawl.reminders")
def reminders() -> int:
    from app.services import alerts

    return run(alerts.daily_reminders)


@celery.task(name="crawl.reconcile_ledger")
def reconcile_ledger() -> int:
    from app.services import purchases
    from app.services.app_config import get_config

    async def _go(ctx) -> int:
        return await purchases.reconcile(ctx.db, ctx.pg, await get_config(ctx.db))

    return run(_go)
