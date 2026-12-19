"""Dashboard: alerts, deals matched to interests and plans, upcoming plans, spend rollups."""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal

from app.core.context import Ctx
from app.core.util import from_mongo, today, utcnow
from app.db.mongo import DEALS
from app.services import alerts, plans, purchases, watchlist
from app.services.users import member_name_map

Period = Literal["month", "quarter", "year"]
GROUPS = {
    "food": "Food",
    "groceries": "Food",
    "travel": "Travel",
    "electronics": "Electronics",
}
GROUP_ORDER = ["Food", "Travel", "Electronics", "Household & other"]


def period_range(period: Period, ref: date | None = None) -> tuple[date, date]:
    ref = ref or today()
    if period == "year":
        return date(ref.year, 1, 1), date(ref.year, 12, 31)
    if period == "quarter":
        q_start = 3 * ((ref.month - 1) // 3) + 1
        start = date(ref.year, q_start, 1)
        end_month = q_start + 2
    else:
        start = date(ref.year, ref.month, 1)
        end_month = ref.month
    nxt = date(ref.year + (end_month // 12), end_month % 12 + 1, 1)
    return start, nxt - timedelta(days=1)


async def spend(
    ctx: Ctx, user: Any, period: Period = "month", ref: date | None = None
) -> dict[str, Any]:
    start, end = period_range(period, ref)
    rows = await ctx.pg.all(
        """SELECT member_id, category, SUM(amount) AS total FROM spend_ledger
           WHERE user_id=:u AND txn_date BETWEEN :s AND :e GROUP BY 1, 2""",
        u=user.id,
        s=start,
        e=end,
    )
    names = member_name_map(user.doc)
    members: dict[str, dict[str, Decimal]] = {}
    by_category: dict[str, Decimal] = {}
    total = Decimal("0.00")
    for r in rows:
        name = names.get(r["member_id"], "Other")
        group = GROUPS.get(r["category"], "Household & other")
        members.setdefault(name, {g: Decimal("0.00") for g in GROUP_ORDER})
        members[name][group] += r["total"]
        by_category[r["category"]] = by_category.get(r["category"], Decimal(0)) + r["total"]
        total += r["total"]
    biggest = max((sum(v.values()) for v in members.values()), default=Decimal(0))
    rows_out = []
    for name, groups in sorted(members.items(), key=lambda kv: -sum(kv[1].values())):
        member_total = sum(groups.values())
        rows_out.append(
            {
                "member": name,
                "total": member_total,
                "segments": [
                    {
                        "group": g,
                        "amount": groups[g],
                        "pct": float(groups[g] / biggest * 100) if biggest else 0.0,
                    }
                    for g in GROUP_ORDER
                ],
            }
        )
    return {
        "period": period,
        "start": start,
        "end": end,
        "total": total,
        "members": rows_out,
        "categories": sorted(by_category.items(), key=lambda kv: -kv[1]),
    }


def _interest_terms(user: Any, event_titles: list[str], watch_titles: list[str]) -> dict[str, set]:
    doc = user.doc
    shop = doc.get("shopping_prefs") or {}
    travel = doc.get("travel_prefs") or {}
    terms: dict[str, set] = {
        "stores": {
            s.lower()
            for s in shop.get("household_stores", [])
            + shop.get("apparel_brands", [])
            + shop.get("other_stores", [])
        },
        "hobbies": {h.lower() for h in doc.get("hobbies", [])},
        "travel": {
            t.lower()
            for t in travel.get("airlines", [])
            + travel.get("places", [])
            + travel.get("countries", [])
            + travel.get("vacation_styles", [])
        },
        "plans": {w.lower() for t in event_titles + watch_titles for w in t.split() if len(w) > 3},
    }
    for m in doc.get("family", []):
        terms["hobbies"] |= {i.lower() for i in m.get("interests", [])}
    return terms


def score_deal(deal: dict, terms: dict[str, set]) -> tuple[int, str]:
    hay = " ".join(
        [deal.get("title", ""), deal.get("retailer", ""), " ".join(deal.get("tags", []))]
    ).lower()
    score, reasons = 0, []
    if any(w in hay for w in terms["plans"]):
        score += 3
        reasons.append("Upcoming plan")
    if any(s and s in hay for s in terms["stores"]):
        score += 2
        reasons.append("Preferred store")
    if any(t and t in hay for t in terms["travel"]):
        score += 1
        reasons.append("Travel interest")
    if any(h and h in hay for h in terms["hobbies"]):
        score += 1
        reasons.append("Hobby")
    return score, ", ".join(reasons)


async def deals(ctx: Ctx, user: Any, limit: int = 10) -> list[dict]:
    events = await plans.list_events(ctx, user.id, upcoming_days=90)
    watch = await watchlist.list_items(ctx, user.id)
    terms = _interest_terms(
        user,
        [e["title"] for e in events] + [i["title"] for e in events for i in e["items"]],
        [w["title"] for w in watch],
    )
    out: list[dict] = []
    # Watched / event items currently below their baseline or target are deals too.
    for w in watch:
        cur = w.get("current_price")
        ref = w.get("target_price") or w.get("high_price")
        if cur is not None and ref is not None and cur < ref:
            out.append(
                {
                    "title": w["title"],
                    "retailer": w.get("retailer_domain") or "",
                    "url": w.get("url"),
                    "price": cur,
                    "list_price": w.get("high_price"),
                    "expires_at": None,
                    "score": 4,
                    "reason": "On your watchlist",
                    "member_id": w.get("member_id"),
                }
            )
    now = utcnow()
    cursor = ctx.db[DEALS].find({"expires_at": {"$gt": now}}).sort("expires_at", 1).limit(300)
    async for raw in cursor:
        d = from_mongo(raw)
        s, reason = score_deal(d, terms)
        if s > 0:
            out.append({**d, "score": s, "reason": reason})
    far = now + timedelta(days=3650)
    out.sort(key=lambda d: (d.get("expires_at") or far, -d["score"]))
    return out[:limit]


async def summary(ctx: Ctx, user: Any, period: Period = "month") -> dict[str, Any]:
    returns = await purchases.open_returns(ctx.db, ctx.pg, user.id, within_days=60)
    events = await plans.list_events(ctx, user.id, upcoming_days=60)
    policies = [p for p in await plans.list_policies(ctx, user.id) if 0 <= p["days_left"] <= 45]
    return {
        "alerts": await alerts.list_alerts(ctx, user.id, limit=6),
        "alert_count": await alerts.count_open(ctx, user.id),
        "returns": returns,
        "returns_count": len(returns),
        "price_drop_total": sum((r["price_drop"] for r in returns), Decimal("0.00")),
        "events": events,
        "renewals": policies,
        "deals": await deals(ctx, user),
        "spend": await spend(ctx, user, period),
    }
