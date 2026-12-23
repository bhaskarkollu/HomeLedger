"""Market search: is the same (or a similar) item cheaper somewhere else right now?

For active users, every purchase line still inside its return window (and every watchlist
item) is searched on the admin-configured market sources by the crawler sandbox. Results
come back as CrawlResultV1(kind="market"); each offer is scored against the item
(app/services/matching.py) and stored in Postgres `market_offers`.

An identical item that is cheaper than what you paid raises a `price_match` alert (ask the
store to price-match, or return and rebuy). Cheaper similar items are listed on the
purchases screen and in the daily digest.
"""

import hashlib
import uuid
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlsplit

import structlog

from app.core.context import Ctx
from app.core.util import earliest_today, today, utcnow
from app.crawl.contracts import CrawlJobV1, CrawlResultV1, JobItem, MarketSourceV1
from app.db.mongo import USERS
from app.services import alerts
from app.services.app_config import AppConfig, get_config
from app.services.matching import score

log = structlog.get_logger("market")

CLAIM_SQL = """
UPDATE tracked_items SET next_market_at = now() + interval '30 minutes'
WHERE id IN (
  SELECT id FROM tracked_items
  WHERE active AND user_id = ANY(:users) AND next_market_at <= now()
    AND (kind <> 'return' OR return_by >= CAST(:today AS date))
  ORDER BY (kind = 'return') DESC, return_by NULLS LAST, next_market_at
  LIMIT :n FOR UPDATE SKIP LOCKED)
RETURNING id, title, market_query, sku, gtin, brand, model, url
"""


async def active_user_ids(ctx: Ctx, config: AppConfig) -> list[str]:
    """Users who are not disabled and have signed in within `active_user_days`."""
    cutoff = utcnow() - timedelta(days=config.notifications.active_user_days)
    cursor = ctx.db[USERS].find(
        {"disabled": {"$ne": True}, "last_login_at": {"$gte": cutoff}}, {"user_id": 1}
    )
    return [d["user_id"] async for d in cursor if d.get("user_id")]


def sources(config: AppConfig) -> list[MarketSourceV1]:
    return [
        MarketSourceV1(name=s.name, search_url=s.search_url, api=s.api)
        for s in config.market.sources
        if s.enabled and (s.api or (s.search_url and "{q}" in s.search_url))
    ]


async def expire_returns(ctx: Ctx) -> int:
    """Stop tracking purchase lines whose return window has closed."""
    rows = await ctx.pg.all(
        """UPDATE tracked_items SET active=false
           WHERE kind='return' AND active AND return_by < CAST(:t AS date) RETURNING id""",
        t=earliest_today(),  # closed everywhere; per-user screens use their own today
    )
    return len(rows)


async def dispatch(ctx: Ctx, user_ids: list[str] | None = None) -> int:
    """Publish market-search jobs for due items of active users (run hourly)."""
    from app.services.crawl import _publish, ensure_streams

    config = await get_config(ctx.db)
    srcs = sources(config)
    if not config.flags.market_search or not srcs:
        return 0
    await expire_returns(ctx)
    users = user_ids if user_ids is not None else await active_user_ids(ctx, config)
    if not users:
        return 0
    await ensure_streams(ctx)
    rows = await ctx.pg.all(
        CLAIM_SQL, users=users, today=earliest_today(), n=ctx.settings.crawl_batch_size
    )
    items = [
        JobItem(
            tracked_item_id=str(r["id"]),
            query=(r["market_query"] or r["title"])[:200],
            sku=r["sku"],
            gtin=r["gtin"],
            brand=r["brand"],
            model=r["model"],
            domain=_host(r["url"]),
        )
        for r in rows
    ]
    for start in range(0, len(items), 10):
        await _publish(
            ctx,
            CrawlJobV1(
                job_id=uuid.uuid4().hex,
                kind="market",
                items=items[start : start + 10],
                sources=srcs,
                max_results=config.market.max_results_per_source,
            ),
        )
    if items:
        log.info("market_dispatched", items=len(items), users=len(users))
    return len(items)


def _host(url: str | None) -> str | None:
    host = urlsplit(url or "").hostname
    return host.removeprefix("www.") if host else None


def next_search(item: dict, config: AppConfig):
    hours = config.market.interval_h
    if item["kind"] == "return" and item.get("return_by"):
        if (item["return_by"] - today()).days <= config.crawl.return_final_days:
            hours = config.market.final_days_interval_h
    return utcnow() + timedelta(hours=hours)


UPSERT_OFFER = """
INSERT INTO market_offers (tracked_item_id, user_id, source, retailer, title, url, price,
                           currency, in_stock, match, score, reason)
VALUES (:t, :u, :src, :ret, :title, :url, :price, :cur, :stock, :match, :score, :reason)
ON CONFLICT (tracked_item_id, url) DO UPDATE SET
  price = EXCLUDED.price, in_stock = EXCLUDED.in_stock, title = EXCLUDED.title,
  match = EXCLUDED.match, score = EXCLUDED.score, reason = EXCLUDED.reason,
  last_seen_at = now()
"""


async def handle_result(ctx: Ctx, result: CrawlResultV1, config: AppConfig) -> int:
    if not result.tracked_item_id:
        return 0
    item = await ctx.pg.one("SELECT * FROM tracked_items WHERE id=:i", i=result.tracked_item_id)
    if not item:
        return 0
    stored = 0
    own_host = item.get("retailer_domain")
    for offer in result.offers:
        url = str(offer.url)
        same_retailer = bool(own_host and _host(url) == own_host)
        m = score(
            item["title"],
            offer.title,
            gtin=item.get("gtin"),
            offer_gtin=offer.gtin,
            model=item.get("model"),
            offer_mpn=offer.mpn,
            sku=item.get("sku"),
            offer_sku=offer.sku,
            same_retailer=same_retailer,
            brand=item.get("brand"),
            offer_brand=offer.brand,
            similar_threshold=config.market.similar_threshold,
        )
        if m.kind is None:
            continue
        await ctx.pg.execute(
            UPSERT_OFFER,
            t=item["id"],
            u=item["user_id"],
            src=offer.source[:60],
            ret=offer.retailer[:120],
            title=offer.title[:300],
            url=url,
            price=offer.price,
            cur=offer.currency[:3],
            stock=offer.in_stock,
            match=m.kind,
            score=Decimal(str(m.score)),
            reason=m.reason[:200],
        )
        stored += 1
        await _maybe_alert(ctx, item, offer.retailer, offer.title, url, offer.price, m.kind, config)
    await ctx.pg.execute(
        """UPDATE tracked_items SET last_market_at=now(), next_market_at=:n WHERE id=:i""",
        n=next_search(item, config),
        i=item["id"],
    )
    # Forget offers we haven't seen for a week (sold out, delisted, URL changed)
    await ctx.pg.execute(
        "DELETE FROM market_offers WHERE tracked_item_id=:i AND last_seen_at < now() - "
        "interval '7 days'",
        i=item["id"],
    )
    return stored


async def _maybe_alert(
    ctx: Ctx,
    item: dict,
    retailer: str,
    title: str,
    url: str,
    price: Decimal,
    match: str,
    config: AppConfig,
) -> None:
    paid = item.get("baseline_price") or item.get("target_price")
    if paid is None or match != "identical":
        return
    if not alerts.is_price_drop(paid, price, config.price_drop.min_abs, config.price_drop.min_pct):
        return
    saving = paid - price
    left = (item["return_by"] - today()).days if item.get("return_by") else None
    when = f" Return window ends in {left} day{'s' if left != 1 else ''}." if left else ""
    # One alert per item, retailer and price: a further drop alerts again, a repeat doesn't
    ref = (
        f"{item['id']}:"
        + hashlib.sha1(  # noqa: S324 - dedupe key, not security
            f"{_host(url)}|{price}".encode()
        ).hexdigest()[:12]
    )
    await alerts.raise_alert(
        ctx,
        item["user_id"],
        "price_match",
        ref,
        f"{item['title'][:80]} is ${saving:.2f} cheaper at {retailer}",
        f"Same item for ${price} at {retailer} (you paid ${paid}). Ask the store to "
        f"price-match, or return it and buy it again.{when}",
        None,
        url,
    )


async def offers_for_items(ctx: Ctx, item_ids: list) -> dict[str, list[dict]]:
    if not item_ids:
        return {}
    rows = await ctx.pg.all(
        """SELECT o.*, t.baseline_price FROM market_offers o
           JOIN tracked_items t ON t.id = o.tracked_item_id
           WHERE o.tracked_item_id = ANY(:ids)
           ORDER BY o.match = 'identical' DESC, o.price""",
        ids=item_ids,
    )
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(str(r["tracked_item_id"]), []).append(r)
    return out


async def best_by_purchase(ctx: Ctx, purchase_ids: list[str]) -> dict[str, dict]:
    """Cheapest identical (else similar) offer below the price paid, per purchase."""
    if not purchase_ids:
        return {}
    rows = await ctx.pg.all(
        """SELECT DISTINCT ON (t.purchase_id) t.purchase_id, t.title AS item_title,
                  t.baseline_price, o.retailer, o.title, o.url, o.price, o.match,
                  t.baseline_price - o.price AS saving
           FROM tracked_items t JOIN market_offers o ON o.tracked_item_id = t.id
           WHERE t.purchase_id = ANY(:ids) AND t.active AND o.price < t.baseline_price
           ORDER BY t.purchase_id, o.match = 'identical' DESC,
                    t.baseline_price - o.price DESC""",
        ids=purchase_ids,
    )
    return {r["purchase_id"]: r for r in rows}


async def similar_cheaper(ctx: Ctx, user_id: str, config: AppConfig, limit: int = 5):
    """Similar items noticeably cheaper than what you paid (for the daily digest)."""
    pct = Decimal(str(config.market.similar_min_saving_pct))
    return await ctx.pg.all(
        """SELECT t.title AS item_title, t.baseline_price, o.retailer, o.title, o.url, o.price
           FROM market_offers o JOIN tracked_items t ON t.id = o.tracked_item_id
           WHERE o.user_id=:u AND t.active AND o.match='similar'
             AND o.last_seen_at > now() - interval '1 day'
             AND o.price <= t.baseline_price * (1 - CAST(:pct AS numeric) / 100)
           ORDER BY t.baseline_price - o.price DESC LIMIT :l""",
        u=user_id,
        pct=pct,
        l=limit,
    )


async def check_now(ctx: Ctx, user_id: str, purchase_id: str) -> int:
    """Ask for an immediate price check and market search of a purchase's lines."""
    rows = await ctx.pg.all(
        """UPDATE tracked_items SET next_market_at=now(), next_check_at=now()
           WHERE user_id=:u AND purchase_id=:r AND active RETURNING id""",
        u=user_id,
        r=purchase_id,
    )
    return len(rows)


async def returnable_now(ctx: Ctx, user_id: str) -> dict:
    """What can still be returned as of right now (household time zone)."""
    from app.core.util import local_now
    from app.services.purchases import open_returns

    items = await open_returns(ctx.db, ctx.pg, user_id, within_days=366)
    value = sum((p["paid"] for p in items), Decimal("0.00"))
    return {
        "as_of": local_now(),
        "count": len(items),
        "value": value,
        "closing_7d": sum(1 for p in items if p["days_left"] <= 7),
        "last_day_today": [p for p in items if p["days_left"] == 0],
        "soonest": items[0] if items else None,
        "items": items,
    }
