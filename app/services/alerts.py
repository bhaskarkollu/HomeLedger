"""Alert engine: price drops, return deadlines, renewals and upcoming events.

All inserts are idempotent through UNIQUE (user_id, kind, ref_id, due_at).
"""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

from app.core.context import Ctx
from app.core.errors import NotFound
from app.core.util import (
    as_date,
    from_mongo,
    local_tz,
    to_mongo,
    today,
    use_timezone,
    user_timezone,
)
from app.db.mongo import PURCHASES, USERS
from app.services.app_config import get_config
from app.services.plans import _uuid

INSERT = """
INSERT INTO alerts (user_id, kind, ref_id, title, body, due_at, link)
VALUES (:u, :k, :r, :t, :b, :d, :l)
ON CONFLICT DO NOTHING
"""


def _due(d) -> datetime:
    """9 am on that local calendar day, stored as the UTC instant."""
    return datetime.combine(d, time(9, 0), tzinfo=local_tz()).astimezone(UTC)


def is_price_drop(paid: Decimal, now: Decimal, min_abs: float, min_pct: float) -> bool:
    if now >= paid or paid <= 0:
        return False
    diff = paid - now
    return diff >= Decimal(str(min_abs)) or (diff / paid * 100) >= Decimal(str(min_pct))


async def raise_alert(
    ctx: Ctx,
    user_id: str,
    kind: str,
    ref_id: str,
    title: str,
    body: str,
    due: datetime | None,
    link: str | None = None,
) -> None:
    await ctx.pg.execute(
        INSERT, u=user_id, k=kind, r=ref_id, t=title[:200], b=body[:500], d=due, l=link
    )


async def price_drop_check(ctx: Ctx, item: dict, price: Decimal) -> None:
    config = await get_config(ctx.db)
    baseline = item.get("baseline_price")
    target = item.get("target_price")
    day = _due(today())
    if (
        item["kind"] == "return"
        and baseline is not None
        and is_price_drop(baseline, price, config.price_drop.min_abs, config.price_drop.min_pct)
    ):
        days_left = (item["return_by"] - today()).days if item.get("return_by") else None
        await raise_alert(
            ctx,
            item["user_id"],
            "price_drop",
            str(item["id"]),
            f"{item['title']} dropped ${baseline - price:.2f}",
            f"Paid ${baseline}, now ${price}."
            + (f" Return window ends in {days_left} days." if days_left is not None else ""),
            day,
            "/purchases",
        )
    elif item["kind"] in ("watch", "event") and target is not None and price <= target:
        await raise_alert(
            ctx,
            item["user_id"],
            "target_price",
            str(item["id"]),
            f"{item['title']} hit your target",
            f"Now ${price} (target ${target}).",
            day,
            "/watchlist",
        )


async def daily_reminders(ctx: Ctx) -> int:
    """Return, renewal and event reminders for every user (run hourly; idempotent).

    "N days left" is counted from today in each user's own time zone."""
    config = await get_config(ctx.db)
    created = 0
    async for user in ctx.db[USERS].find(
        {"disabled": {"$ne": True}}, {"user_id": 1, "timezone": 1}
    ):
        with use_timezone(user_timezone(user)):
            created += await _reminders_for(ctx, user["user_id"], config)
    return created


async def _reminders_for(ctx: Ctx, user_id: str, config) -> int:
    created = 0
    t = today()
    horizon = max(config.reminders.return_days or [0])
    cursor = ctx.db[PURCHASES].find(
        {
            "user_id": user_id,
            "kept": False,
            "return_by": {"$gte": to_mongo(t), "$lte": to_mongo(t + timedelta(days=horizon))},
        }
    )
    async for raw in cursor:
        p = from_mongo(raw)
        days = (as_date(p["return_by"]) - t).days
        if days in config.reminders.return_days:
            what = p["items"][0]["name"] if p.get("items") else f"{p['store']} purchase"
            if len(p.get("items") or []) > 1:
                what += f" +{len(p['items']) - 1} more"
            if days == 0:
                title = f"Today is the last day to return {what} ({p['store']})"
            elif days == 1:
                title = f"Return window for {what} ({p['store']}) closes tomorrow"
            else:
                title = f"Return window for {what} ({p['store']}) closes in {days} days"
            await raise_alert(
                ctx,
                p["user_id"],
                "return_due",
                str(p["_id"]),
                title,
                f"Bought {as_date(p['purchased_at']):%b %-d} for ${p['paid']}; return by "
                f"{as_date(p['return_by']):%a %b %-d}. Mark it kept or start the return.",
                _due(t),
                f"/purchases/{p['_id']}",
            )
            created += 1
    for days in config.reminders.renewal_days:
        rows = await ctx.pg.all(
            "SELECT * FROM policies WHERE user_id=:u AND expiry_date = :d",
            u=user_id,
            d=t + timedelta(days=days),
        )
        for r in rows:
            await raise_alert(
                ctx,
                r["user_id"],
                "renewal_due",
                str(r["id"]),
                f"{r['provider']} {r['kind']} renews in {days} days",
                f"Expires {r['expiry_date']}"
                + (f", ${r['premium']} per {r['cycle']}" if r["premium"] else "")
                + ". Compare before it auto-renews." * bool(r["auto_renew"]),
                _due(t),
                "/plans",
            )
            created += 1
    for days in config.reminders.event_days:
        rows = await ctx.pg.all(
            "SELECT * FROM events WHERE user_id=:u AND event_date = :d",
            u=user_id,
            d=t + timedelta(days=days),
        )
        for r in rows:
            await raise_alert(
                ctx,
                r["user_id"],
                "event_soon",
                str(r["id"]),
                f"{r['title']} in {days} days",
                "Check the purchase list and order in time.",
                _due(t),
                "/plans",
            )
            created += 1
    return created


async def list_alerts(ctx: Ctx, user_id: str, status: str = "open", limit: int = 50) -> list[dict]:
    return await ctx.pg.all(
        """SELECT * FROM alerts WHERE user_id=:u AND status=:s
           ORDER BY due_at DESC NULLS LAST, created_at DESC LIMIT :l""",
        u=user_id,
        s=status,
        l=limit,
    )


async def count_open(ctx: Ctx, user_id: str) -> int:
    row = await ctx.pg.one(
        "SELECT COUNT(*) AS n FROM alerts WHERE user_id=:u AND status='open'", u=user_id
    )
    return int(row["n"]) if row else 0


async def dismiss(ctx: Ctx, user_id: str, alert_id: str) -> None:
    if not await ctx.pg.execute(
        "UPDATE alerts SET status='dismissed' WHERE id=:i AND user_id=:u",
        i=_uuid(alert_id),
        u=user_id,
    ):
        raise NotFound("Alert not found")
