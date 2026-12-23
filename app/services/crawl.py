"""Crawl dispatcher and result ingester.

The app never contacts retailers. It claims due tracked items, publishes jobs on the
`crawl:jobs` Redis stream, and ingests schema-validated results from `crawl:results`.
"""

import uuid
from datetime import datetime, timedelta

import structlog
from pydantic import ValidationError

from app.core.context import Ctx
from app.core.util import (
    earliest_today,
    local_day_start_utc,
    to_mongo,
    today,
    use_timezone,
    utcnow,
)
from app.crawl.contracts import (
    APP_GROUP,
    JOBS_STREAM,
    RESULTS_STREAM,
    SANDBOX_GROUP,
    CrawlJobV1,
    CrawlResultV1,
    JobItem,
)
from app.db.mongo import DEALS
from app.services import alerts
from app.services.app_config import AppConfig, get_config
from app.services.users import timezone_of

log = structlog.get_logger("crawl")

CLAIM_SQL = """
UPDATE tracked_items SET next_check_at = now() + interval '15 minutes'
WHERE id IN (
  SELECT id FROM tracked_items
  WHERE active AND url IS NOT NULL AND next_check_at <= now()
    AND (kind <> 'return' OR return_by >= CAST(:earliest AS date))
  ORDER BY next_check_at
  LIMIT :n FOR UPDATE SKIP LOCKED)
RETURNING id, url, retailer_domain, needs_js, api_source, sku
"""


async def ensure_streams(ctx: Ctx) -> None:
    r = ctx.crawl_redis.client
    for stream, group in ((JOBS_STREAM, SANDBOX_GROUP), (RESULTS_STREAM, APP_GROUP)):
        try:
            await r.xgroup_create(stream, group, id="0", mkstream=True)
        except Exception as exc:  # noqa: BLE001 - BUSYGROUP means it already exists
            if "BUSYGROUP" not in str(exc):
                raise


async def _publish(ctx: Ctx, job: CrawlJobV1) -> None:
    await ctx.crawl_redis.client.xadd(
        JOBS_STREAM, {"payload": job.model_dump_json()}, maxlen=10_000, approximate=True
    )


async def dispatch_due(ctx: Ctx) -> int:
    config = await get_config(ctx.db)
    if not config.flags.price_tracking:
        return 0
    await ensure_streams(ctx)
    rows = await ctx.pg.all(CLAIM_SQL, n=ctx.settings.crawl_batch_size, earliest=earliest_today())
    if not rows:
        return 0
    items = []
    for r in rows:
        try:
            if not r["url"]:
                continue
            items.append(
                JobItem(
                    tracked_item_id=str(r["id"]),
                    url=r["url"],
                    domain=r["retailer_domain"],
                    needs_js=r["needs_js"],
                    api_source=r["api_source"],
                    sku=r["sku"],
                )
            )
        except ValidationError:
            await ctx.pg.execute(
                "UPDATE tracked_items SET active=false, last_error='bad url' WHERE id=:i", i=r["id"]
            )
    for start in range(0, len(items), 25):
        await _publish(
            ctx, CrawlJobV1(job_id=uuid.uuid4().hex, kind="price", items=items[start : start + 25])
        )
    log.info("dispatched", items=len(items))
    return len(items)


async def dispatch_deal_feeds(ctx: Ctx) -> int:
    config = await get_config(ctx.db)
    if not config.deal_feeds:
        return 0
    await ensure_streams(ctx)
    job = CrawlJobV1(
        job_id=uuid.uuid4().hex,
        kind="deal_feed",
        items=[JobItem(url=str(u)) for u in config.deal_feeds],
    )
    await _publish(ctx, job)
    return len(job.items)


async def enqueue_receipt_link(ctx: Ctx, receipt_id: str, url: str) -> None:
    await ensure_streams(ctx)
    await _publish(
        ctx,
        CrawlJobV1(
            job_id=uuid.uuid4().hex,
            kind="receipt_link",
            ref_id=receipt_id,
            items=[JobItem(url=url)],
        ),
    )


def next_check(item: dict, config: AppConfig, now: datetime) -> datetime:
    c = config.crawl
    if item["kind"] == "return" and item.get("return_by"):
        left = (item["return_by"] - today()).days
        hours = c.return_final_interval_h if left <= c.return_final_days else c.return_interval_h
    else:
        hours = c.watch_interval_h
    return now + timedelta(hours=hours)


async def ingest_results(ctx: Ctx, max_messages: int = 500, block_ms: int = 1000) -> int:
    await ensure_streams(ctx)
    r = ctx.crawl_redis.client
    resp = await r.xreadgroup(
        APP_GROUP, "ingester", {RESULTS_STREAM: ">"}, count=max_messages, block=block_ms
    )
    handled = 0
    config = await get_config(ctx.db)
    for _stream, messages in resp or []:
        for msg_id, fields in messages:
            try:
                result = CrawlResultV1.model_validate_json(fields.get("payload", "{}"))
                await handle_result(ctx, result, config)
                handled += 1
            except ValidationError as exc:
                log.warning("result_rejected", errors=exc.error_count())
            except Exception:  # noqa: BLE001 - one bad message must not block the stream
                log.exception("result_failed")
            finally:
                await r.xack(RESULTS_STREAM, APP_GROUP, msg_id)
    return handled


async def handle_result(ctx: Ctx, result: CrawlResultV1, config: AppConfig) -> None:
    """Apply one sandbox result, in the time zone of the user who owns the item."""
    owner = None
    if result.tracked_item_id:
        row = await ctx.pg.one(
            "SELECT user_id FROM tracked_items WHERE id = CAST(:i AS uuid)",
            i=result.tracked_item_id,
        )
        owner = row["user_id"] if row else None
    tz = await timezone_of(ctx.db, owner) if owner else None
    with use_timezone(tz):
        await _handle_result(ctx, result, config)


async def _handle_result(ctx: Ctx, result: CrawlResultV1, config: AppConfig) -> None:
    if result.kind == "receipt_link":
        from app.services import receipts

        await receipts.attach_html(
            ctx,
            result.ref_id or "",
            result.html,
            None if result.ok else (result.error or "Could not fetch"),
        )
        return
    if result.kind == "deal_feed":
        await store_deals(ctx, result)
        return
    if result.kind == "market":
        from app.services import market

        await market.handle_result(ctx, result, config)
        return
    if not result.tracked_item_id:
        return
    item = await ctx.pg.one("SELECT * FROM tracked_items WHERE id=:i", i=result.tracked_item_id)
    if not item:
        return
    now = utcnow()
    if result.ok and result.price is not None:
        await ctx.pg.execute(
            """INSERT INTO price_observations (tracked_item_id, observed_at, price, in_stock,
                   source) VALUES (:i, :t, :p, :s, :src) ON CONFLICT DO NOTHING""",
            i=item["id"],
            t=result.observed_at,
            p=result.price,
            s=result.in_stock,
            src=result.source,
        )
        await ctx.pg.execute(
            """UPDATE tracked_items SET consecutive_failures=0, last_error=NULL,
                   last_checked_at=:now, next_check_at=:nc WHERE id=:i""",
            now=now,
            nc=next_check(item, config, now),
            i=item["id"],
        )
        await alerts.price_drop_check(ctx, item, result.price)
    else:
        failures = item["consecutive_failures"] + 1
        active = failures < config.crawl.max_consecutive_failures
        await ctx.pg.execute(
            """UPDATE tracked_items SET consecutive_failures=:f, last_error=:e, active=:a,
                   last_checked_at=:now, next_check_at=:nc WHERE id=:i""",
            f=failures,
            e=(result.error or "no_structured_price")[:200],
            a=active,
            now=now,
            nc=next_check(item, config, now),
            i=item["id"],
        )
        if not active:
            await alerts.raise_alert(
                ctx,
                item["user_id"],
                "tracking_paused",
                str(item["id"]),
                f"Price tracking paused for {item['title']}",
                "The store page has no readable price. Add prices by hand or try another link.",
                local_day_start_utc(today()),
                "/watchlist",
            )


async def store_deals(ctx: Ctx, result: CrawlResultV1) -> int:
    now = utcnow()
    count = 0
    for d in result.deals:
        await ctx.db[DEALS].update_one(
            {"url": str(d.url)},
            {
                "$set": to_mongo(
                    {
                        "retailer": d.retailer,
                        "title": d.title,
                        "price": d.price,
                        "list_price": d.list_price,
                        "currency": d.currency,
                        "tags": d.tags,
                        "expires_at": d.expires_at or now + timedelta(days=7),
                        "source": "feed",
                        "updated_at": now,
                    }
                ),
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )
        count += 1
    return count
