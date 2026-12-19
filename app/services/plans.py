"""Events with purchase lists, insurance policies and subscriptions."""

from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from app.core.context import Ctx
from app.core.errors import NotFound, ValidationFailed
from app.core.util import as_date, money, today

EVENT_KINDS = [
    "birthday",
    "anniversary",
    "family_day",
    "get_together",
    "meetup",
    "holiday",
    "trip",
    "other",
]
POLICY_KINDS = ["personal", "home", "auto", "rental", "travel", "subscription"]
CYCLES = ["monthly", "quarterly", "semiannual", "annual", "one_time"]


def _uuid(value: str) -> str:
    import uuid

    try:
        return str(uuid.UUID(str(value)))
    except ValueError as exc:
        raise NotFound("Not found") from exc


# ----- events ---------------------------------------------------------------


def _event_fields(data: dict[str, Any], member_ids: list[str]) -> dict[str, Any]:
    title = str(data.get("title", "")).strip()
    event_date = as_date(data.get("event_date"))
    kind = str(data.get("kind") or "other")
    errors = []
    if not title:
        errors.append({"loc": ["title"], "msg": "Required"})
    if not event_date:
        errors.append({"loc": ["event_date"], "msg": "Required (YYYY-MM-DD)"})
    if kind not in EVENT_KINDS:
        errors.append({"loc": ["kind"], "msg": f"One of {', '.join(EVENT_KINDS)}"})
    members = data.get("member_ids") or []
    if isinstance(members, str):
        members = [m for m in members.split(",") if m]
    members = [m for m in members if m in member_ids or m in ("me", "household")]
    if errors:
        raise ValidationFailed("Event is invalid", errors)
    return {
        "title": title,
        "kind": kind,
        "event_date": event_date,
        "member_ids": members,
        "notes": (data.get("notes") or "").strip() or None,
        "budget": money(data.get("budget"), None),
    }


async def create_event(ctx: Ctx, user_id: str, data: dict, member_ids: list[str]) -> dict:
    f = _event_fields(data, member_ids)
    row = await ctx.pg.one(
        """INSERT INTO events (user_id, title, kind, event_date, member_ids, notes, budget)
           VALUES (:u, :title, :kind, :event_date, :member_ids, :notes, :budget) RETURNING *""",
        u=user_id,
        **f,
    )
    return {**row, "items": []}


async def update_event(
    ctx: Ctx, user_id: str, event_id: str, data: dict, member_ids: list[str]
) -> dict:
    f = _event_fields(data, member_ids)
    row = await ctx.pg.one(
        """UPDATE events SET title=:title, kind=:kind, event_date=:event_date,
               member_ids=:member_ids, notes=:notes, budget=:budget
           WHERE id=:id AND user_id=:u RETURNING *""",
        id=_uuid(event_id),
        u=user_id,
        **f,
    )
    if not row:
        raise NotFound("Event not found")
    return row


async def delete_event(ctx: Ctx, user_id: str, event_id: str) -> None:
    if not await ctx.pg.execute(
        "DELETE FROM events WHERE id=:id AND user_id=:u", id=_uuid(event_id), u=user_id
    ):
        raise NotFound("Event not found")


async def add_event_item(ctx: Ctx, user_id: str, event_id: str, data: dict) -> dict:
    event = await ctx.pg.one(
        "SELECT * FROM events WHERE id=:id AND user_id=:u", id=_uuid(event_id), u=user_id
    )
    if not event:
        raise NotFound("Event not found")
    title = str(data.get("title", "")).strip()
    if not title:
        raise ValidationFailed("Item name is required")
    url = (data.get("url") or "").strip() or None
    tracked_id = None
    async with ctx.pg.tx() as conn:
        from app.db.postgres import q_all

        if url:
            _check_url(url)
            rows = await q_all(
                conn,
                """INSERT INTO tracked_items (user_id, kind, title, url, retailer_domain,
                       target_price, event_id)
                   VALUES (:u, 'event', :t, :url, :d, :tp, :e) RETURNING id""",
                u=user_id,
                t=title,
                url=url,
                d=_domain(url),
                tp=money(data.get("target_price"), None),
                e=event["id"],
            )
            tracked_id = rows[0]["id"]
        rows = await q_all(
            conn,
            """INSERT INTO event_items (event_id, title, budget, tracked_item_id, store)
               VALUES (:e, :t, :b, :ti, :s) RETURNING *""",
            e=event["id"],
            t=title,
            b=money(data.get("budget"), None),
            ti=tracked_id,
            s=(data.get("store") or "").strip() or None,
        )
    return rows[0]


async def delete_event_item(ctx: Ctx, user_id: str, item_id: str) -> None:
    row = await ctx.pg.one(
        """SELECT i.id, i.tracked_item_id FROM event_items i JOIN events e ON e.id = i.event_id
           WHERE i.id=:i AND e.user_id=:u""",
        i=_uuid(item_id),
        u=user_id,
    )
    if not row:
        raise NotFound("Item not found")
    await ctx.pg.execute("DELETE FROM event_items WHERE id=:i", i=row["id"])
    if row["tracked_item_id"]:
        await ctx.pg.execute("DELETE FROM tracked_items WHERE id=:i", i=row["tracked_item_id"])


async def list_events(ctx: Ctx, user_id: str, upcoming_days: int | None = None) -> list[dict]:
    sql = "SELECT * FROM events WHERE user_id=:u"
    params: dict[str, Any] = {"u": user_id}
    if upcoming_days is not None:
        sql += " AND event_date BETWEEN CAST(:t AS date) AND CAST(:t AS date) + CAST(:d AS integer)"
        params.update(t=today(), d=upcoming_days)
    else:
        sql += " AND event_date >= CAST(:t AS date) - 30"
        params["t"] = today()
    events = await ctx.pg.all(sql + " ORDER BY event_date", **params)
    if not events:
        return []
    items = await ctx.pg.all(
        """SELECT i.*, t.url, t.baseline_price, t.target_price,
                  (SELECT price FROM price_observations o WHERE o.tracked_item_id=t.id
                   AND o.price IS NOT NULL ORDER BY observed_at DESC LIMIT 1) AS current_price
           FROM event_items i LEFT JOIN tracked_items t ON t.id = i.tracked_item_id
           WHERE i.event_id = ANY(:ids) ORDER BY i.created_at""",
        ids=[e["id"] for e in events],
    )
    by_event: dict[Any, list] = {}
    for it in items:
        by_event.setdefault(it["event_id"], []).append(it)
    for e in events:
        e["items"] = by_event.get(e["id"], [])
        e["days_until"] = (e["event_date"] - today()).days
    return events


# ----- policies -------------------------------------------------------------


def _policy_fields(data: dict[str, Any]) -> dict[str, Any]:
    kind = str(data.get("kind") or "")
    provider = str(data.get("provider", "")).strip()
    expiry = as_date(data.get("expiry_date"))
    cycle = str(data.get("cycle") or "annual")
    errors = []
    if kind not in POLICY_KINDS:
        errors.append({"loc": ["kind"], "msg": f"One of {', '.join(POLICY_KINDS)}"})
    if not provider:
        errors.append({"loc": ["provider"], "msg": "Required"})
    if not expiry:
        errors.append({"loc": ["expiry_date"], "msg": "Required (YYYY-MM-DD)"})
    if cycle not in CYCLES:
        errors.append({"loc": ["cycle"], "msg": f"One of {', '.join(CYCLES)}"})
    if errors:
        raise ValidationFailed("Policy is invalid", errors)
    auto = str(data.get("auto_renew", "false")).lower() in ("true", "1", "on", "yes")
    members = data.get("member_ids") or []
    if isinstance(members, str):
        members = [m for m in members.split(",") if m]
    return {
        "kind": kind,
        "provider": provider,
        "name": (data.get("name") or "").strip() or None,
        "premium": money(data.get("premium"), None),
        "cycle": cycle,
        "start_date": as_date(data.get("start_date")),
        "expiry_date": expiry,
        "auto_renew": auto,
        "member_ids": members,
        "policy_ref": (data.get("policy_ref") or "").strip()[-6:] or None,
    }


async def create_policy(ctx: Ctx, user_id: str, data: dict) -> dict:
    f = _policy_fields(data)
    return await ctx.pg.one(
        """INSERT INTO policies (user_id, kind, provider, name, premium, cycle, start_date,
               expiry_date, auto_renew, member_ids, policy_ref)
           VALUES (:u, :kind, :provider, :name, :premium, :cycle, :start_date, :expiry_date,
                   :auto_renew, :member_ids, :policy_ref) RETURNING *""",
        u=user_id,
        **f,
    )


async def update_policy(ctx: Ctx, user_id: str, policy_id: str, data: dict) -> dict:
    f = _policy_fields(data)
    row = await ctx.pg.one(
        """UPDATE policies SET kind=:kind, provider=:provider, name=:name, premium=:premium,
               cycle=:cycle, start_date=:start_date, expiry_date=:expiry_date,
               auto_renew=:auto_renew, member_ids=:member_ids, policy_ref=:policy_ref
           WHERE id=:id AND user_id=:u RETURNING *""",
        id=_uuid(policy_id),
        u=user_id,
        **f,
    )
    if not row:
        raise NotFound("Policy not found")
    return row


async def delete_policy(ctx: Ctx, user_id: str, policy_id: str) -> None:
    if not await ctx.pg.execute(
        "DELETE FROM policies WHERE id=:id AND user_id=:u", id=_uuid(policy_id), u=user_id
    ):
        raise NotFound("Policy not found")


async def list_policies(ctx: Ctx, user_id: str) -> list[dict]:
    rows = await ctx.pg.all(
        "SELECT * FROM policies WHERE user_id=:u ORDER BY expiry_date", u=user_id
    )
    for r in rows:
        r["days_left"] = (r["expiry_date"] - today()).days
        r["annual_cost"] = _annualize(r["premium"], r["cycle"])
    return rows


def _annualize(premium: Decimal | None, cycle: str) -> Decimal | None:
    if premium is None:
        return None
    factor = {"monthly": 12, "quarterly": 4, "semiannual": 2, "annual": 1, "one_time": 1}[cycle]
    return (premium * factor).quantize(Decimal("0.01"))


def _domain(url: str) -> str | None:
    host = urlsplit(url).hostname
    return host.removeprefix("www.") if host else None


def _check_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValidationFailed("Product link must be a full http(s) URL")
