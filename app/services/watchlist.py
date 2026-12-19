"""Watchlist items, price history and buy-timing advice."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.core.context import Ctx
from app.core.errors import NotFound, ValidationFailed
from app.core.util import money, today, utcnow
from app.services.plans import _check_url, _domain, _uuid

# Typical US retail sale windows (month, start day, end day). Editable later via admin config.
SALE_WINDOWS = [(1, 1, 7), (5, 20, 31), (7, 8, 20), (9, 1, 7), (11, 20, 30), (12, 26, 31)]


@dataclass
class Advice:
    action: str  # BUY_NOW | WAIT | WAIT_FOR_SALE | NEUTRAL | NO_DATA
    reason: str


def _slope(points: list[tuple[datetime, Decimal]]) -> float:
    if len(points) < 3:
        return 0.0
    t0 = points[0][0].timestamp()
    xs = [(p[0].timestamp() - t0) / 86400 for p in points]
    ys = [float(p[1]) for p in points]
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    den = sum((x - mx) ** 2 for x in xs)
    return 0.0 if den == 0 else sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / den


def _sale_within(days: int, start: date) -> bool:
    for offset in range(days + 1):
        d = start + timedelta(days=offset)
        if any(d.month == m and a <= d.day <= b for m, a, b in SALE_WINDOWS):
            return True
    return False


def advise(
    series: list[tuple[datetime, Decimal]],
    target: Decimal | None,
    event_date: date | None = None,
    ship_days: int = 5,
    now: date | None = None,
) -> Advice:
    now = now or today()
    if not series:
        return Advice("NO_DATA", "No prices yet; first check is queued")
    cur = series[-1][1]
    last90 = [p for p in series if p[0].date() >= now - timedelta(days=90)] or series
    low90 = min(p[1] for p in last90)
    if target is not None and cur <= target:
        return Advice("BUY_NOW", f"At or below your target of ${target}")
    if cur <= low90 * Decimal("1.03"):
        return Advice("BUY_NOW", f"Within 3% of the 90-day low (${low90})")
    if event_date and (event_date - now).days <= ship_days + 2:
        return Advice("BUY_NOW", "Needed before the event; order now to arrive in time")
    last14 = [p for p in series if p[0].date() >= now - timedelta(days=14)]
    if _slope(last14) < -0.01:
        return Advice("WAIT", "Price has been falling for two weeks")
    if not event_date and _sale_within(30, now):
        return Advice("WAIT_FOR_SALE", "A common sale window starts within 30 days")
    return Advice("NEUTRAL", f"No strong signal; 90-day low is ${low90}")


async def add(ctx: Ctx, user_id: str, data: dict[str, Any], member_ids: list[str]) -> dict:
    title = str(data.get("title", "")).strip()
    url = (data.get("url") or "").strip()
    if not title:
        raise ValidationFailed("Item name is required")
    if url:
        _check_url(url)
    member = data.get("member_id") or None
    if member and member not in member_ids and member != "household":
        raise ValidationFailed("Unknown family member")
    stores = data.get("stores") or ""
    if isinstance(stores, list):
        stores = ", ".join(stores)
    return await ctx.pg.one(
        """INSERT INTO tracked_items (user_id, member_id, kind, title, url, retailer_domain,
               target_price, stores, notes, api_source, sku)
           VALUES (:u, :m, 'watch', :t, :url, :d, :tp, :s, :n, :api, :sku) RETURNING *""",
        u=user_id,
        m=member,
        t=title,
        url=url or None,
        d=_domain(url) if url else None,
        tp=money(data.get("target_price"), None),
        s=stores.strip() or None,
        n=(data.get("notes") or "").strip() or None,
        api=(data.get("api_source") or "").strip() or None,
        sku=(data.get("sku") or "").strip() or None,
    )


async def remove(ctx: Ctx, user_id: str, item_id: str) -> None:
    if not await ctx.pg.execute(
        "DELETE FROM tracked_items WHERE id=:i AND user_id=:u AND kind='watch'",
        i=_uuid(item_id),
        u=user_id,
    ):
        raise NotFound("Watchlist item not found")


async def record_manual_price(ctx: Ctx, user_id: str, item_id: str, price: str) -> None:
    item = await _get(ctx, user_id, item_id)
    value = money(price, None)
    if value is None or value <= 0:
        raise ValidationFailed("Enter a price like 199.99")
    await ctx.pg.execute(
        """INSERT INTO price_observations (tracked_item_id, observed_at, price, in_stock, source)
           VALUES (:i, :t, :p, true, 'manual')""",
        i=item["id"],
        t=utcnow(),
        p=value,
    )


async def _get(ctx: Ctx, user_id: str, item_id: str) -> dict:
    row = await ctx.pg.one(
        "SELECT * FROM tracked_items WHERE id=:i AND user_id=:u", i=_uuid(item_id), u=user_id
    )
    if not row:
        raise NotFound("Item not found")
    return row


async def prices(ctx: Ctx, user_id: str, item_id: str, days: int = 180) -> list[dict]:
    item = await _get(ctx, user_id, item_id)
    return await ctx.pg.all(
        """SELECT observed_at, price, in_stock, source FROM price_observations
           WHERE tracked_item_id=:i AND observed_at >= now() - make_interval(days => :d)
           AND price IS NOT NULL ORDER BY observed_at""",
        i=item["id"],
        d=days,
    )


async def advice_for(ctx: Ctx, user_id: str, item_id: str) -> Advice:
    item = await _get(ctx, user_id, item_id)
    series = [(r["observed_at"], r["price"]) for r in await prices(ctx, user_id, item_id)]
    event_date = None
    if item.get("event_id"):
        ev = await ctx.pg.one("SELECT event_date FROM events WHERE id=:e", e=item["event_id"])
        event_date = ev["event_date"] if ev else None
    return advise(series, item.get("target_price"), event_date)


async def list_items(ctx: Ctx, user_id: str) -> list[dict]:
    items = await ctx.pg.all(
        """SELECT * FROM tracked_items WHERE user_id=:u AND kind='watch'
           ORDER BY created_at DESC""",
        u=user_id,
    )
    if not items:
        return []
    obs = await ctx.pg.all(
        """SELECT tracked_item_id, observed_at, price FROM price_observations
           WHERE tracked_item_id = ANY(:ids) AND price IS NOT NULL
           AND observed_at >= now() - interval '180 days' ORDER BY observed_at""",
        ids=[i["id"] for i in items],
    )
    series: dict[Any, list] = {}
    for o in obs:
        series.setdefault(o["tracked_item_id"], []).append((o["observed_at"], o["price"]))
    for it in items:
        s = series.get(it["id"], [])
        it["series"] = s
        it["current_price"] = s[-1][1] if s else None
        it["low_price"] = min((p for _, p in s), default=None)
        it["high_price"] = max((p for _, p in s), default=None)
        a = advise(s, it.get("target_price"))
        it["advice"], it["advice_reason"] = a.action, a.reason
        it["sparkline"] = sparkline([p for _, p in s])
    return items


def sparkline(values: list[Decimal], width: int = 300, height: int = 48) -> str:
    """SVG polyline points for a small price chart."""
    if len(values) < 2:
        return ""
    lo, hi = float(min(values)), float(max(values))
    span = (hi - lo) or 1.0
    step = width / (len(values) - 1)
    return " ".join(
        f"{i * step:.1f},{height - 4 - (float(v) - lo) / span * (height - 8):.1f}"
        for i, v in enumerate(values)
    )
