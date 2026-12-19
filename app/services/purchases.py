"""Purchases (Mongo source of truth) with a Postgres spend-ledger projection.

Write order (ADR-001): Mongo first, then Postgres in one transaction. If Postgres fails,
the Mongo change is compensated. A nightly reconciler re-projects anything that drifted.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.errors import NotFound, ValidationFailed
from app.core.util import as_date, from_mongo, money, oid, to_mongo, today, utcnow
from app.db.mongo import PURCHASES
from app.db.postgres import Postgres, q_all, q_exec
from app.services.app_config import CATEGORIES, AppConfig

PAYMENT_MODES = ["card", "cash", "wallet", "gift_card", "other"]


def _member(value: Any, allowed: list[str]) -> str | None:
    if value in (None, "", "me", "self"):
        return None
    if value == "household" or value in allowed:
        return value
    raise ValidationFailed(
        "Unknown family member", [{"loc": ["owner_member_id"], "msg": str(value)}]
    )


def build_purchase(
    user_id: str, data: dict[str, Any], config: AppConfig, member_ids: list[str]
) -> dict[str, Any]:
    """Validate and normalise a purchase payload; compute totals and return window."""
    store = str(data.get("store", "")).strip()
    if not store:
        raise ValidationFailed("Store is required", [{"loc": ["store"], "msg": "Required"}])
    kind = data.get("kind") or ("food" if data.get("food_items") else "retail")
    if kind not in ("retail", "food"):
        raise ValidationFailed("kind must be retail or food")
    purchased = as_date(data.get("purchased_at")) or today()
    owner = _member(data.get("owner_member_id"), member_ids)
    default_category = data.get("category") or (
        "food" if kind == "food" else config.category_for(store)
    )
    if default_category not in CATEGORIES:
        default_category = "other"

    items: list[dict[str, Any]] = []
    food_items: list[dict[str, Any]] = []
    gross = Decimal("0.00")
    discounts = Decimal("0.00")
    for i, raw in enumerate(data.get("items") or [], start=1):
        name = str(raw.get("name", "")).strip()
        if not name:
            continue
        qty = Decimal(str(raw.get("qty") or 1))
        unit = money(raw.get("unit_price")) or Decimal("0.00")
        disc = abs(money(raw.get("discount")) or Decimal("0.00"))
        paid = money(raw.get("paid"), None)
        if paid is None:
            paid = (qty * unit - disc).quantize(Decimal("0.01"))
        category = raw.get("category") or default_category
        items.append(
            {
                "line_no": i,
                "name": name,
                "sku": (raw.get("sku") or "").strip() or None,
                "item_number": (raw.get("item_number") or "").strip() or None,
                "qty": qty,
                "unit_price": unit,
                "discount": disc,
                "paid": paid,
                "category": category if category in CATEGORIES else default_category,
                "member_id": _member(raw.get("member_id"), member_ids)
                if raw.get("member_id")
                else owner,
                "url": (raw.get("url") or "").strip() or None,
            }
        )
        gross += (qty * unit).quantize(Decimal("0.01"))
        discounts += disc
    for i, raw in enumerate(data.get("food_items") or [], start=1):
        dish = str(raw.get("dish") or raw.get("name") or "").strip()
        if not dish:
            continue
        qty = int(raw.get("qty") or 1)
        unit = money(raw.get("unit_price")) or Decimal("0.00")
        paid = money(raw.get("paid"), None) or (unit * qty).quantize(Decimal("0.01"))
        food_items.append(
            {
                "line_no": i,
                "dish": dish,
                "qty": qty,
                "serves": int(raw["serves"]) if raw.get("serves") else None,
                "unit_price": unit,
                "paid": paid,
            }
        )
        gross += paid

    tax = money(data.get("tax")) or Decimal("0.00")
    tip = money(data.get("tip")) or Decimal("0.00")
    net_lines = sum((i["paid"] for i in items), Decimal("0.00")) + sum(
        (f["paid"] for f in food_items), Decimal("0.00")
    )
    item_discounts = discounts
    receipt_discount = abs(money(data.get("discount_total")) or Decimal("0.00"))
    extra = receipt_discount - item_discounts if receipt_discount > item_discounts else Decimal(0)
    discounts = item_discounts + extra
    subtotal = money(data.get("subtotal"), None) or gross
    if items or food_items:
        computed_total = (net_lines - extra + tax + tip).quantize(Decimal("0.01"))
    else:
        computed_total = (subtotal - discounts + tax + tip).quantize(Decimal("0.01"))
    total = money(data.get("total"), None) or computed_total
    if not items and not food_items and total <= 0:
        raise ValidationFailed("Add at least one item or a total amount")
    paid_total = money(data.get("paid"), None) or total

    return_days = data.get("return_days")
    return_by = as_date(data.get("return_by"))
    if return_by is None and kind == "retail":
        days = int(return_days) if return_days not in (None, "") else config.return_days_for(store)
        return_by = purchased + timedelta(days=days) if days > 0 else None

    payment = (data.get("payment_mode") or "card").lower()
    if payment not in PAYMENT_MODES:
        payment = "other"
    last4 = "".join(ch for ch in str(data.get("card_last4") or "") if ch.isdigit())[-4:] or None

    flags = []
    if items and abs(computed_total - total) > Decimal("0.05"):
        flags.append("totals_mismatch")

    return {
        "user_id": user_id,
        "owner_member_id": owner,
        "kind": kind,
        "store": store,
        "location": (data.get("location") or "").strip() or None,
        "purchased_at": purchased,
        "payment_mode": payment,
        "card_last4": last4,
        "category": default_category,
        "items": items,
        "food_items": food_items,
        "subtotal": subtotal,
        "tax": tax,
        "tip": tip,
        "discount_total": discounts,
        "total": total,
        "paid": paid_total,
        "currency": data.get("currency") or "USD",
        "return_by": return_by,
        "kept": bool(data.get("kept", False)),
        "source": data.get("source") or "manual",
        "receipt_id": data.get("receipt_id"),
        "notes": (data.get("notes") or "").strip() or None,
        "flags": flags,
    }


def ledger_lines(purchase_id: str, p: dict[str, Any]) -> list[dict[str, Any]]:
    base = {
        "user_id": p["user_id"],
        "source": "purchase",
        "source_ref": purchase_id,
        "txn_date": p["purchased_at"],
        "merchant": p["store"],
        "card_last4": p.get("card_last4"),
    }
    lines: list[dict[str, Any]] = []
    if p["kind"] == "food" or not p["items"]:
        lines.append(
            {
                **base,
                "line_no": 0,
                "member_id": p["owner_member_id"],
                "category": p["category"],
                "amount": p["paid"],
            }
        )
        return lines
    allocated = Decimal("0.00")
    for item in p["items"]:
        lines.append(
            {
                **base,
                "line_no": item["line_no"],
                "member_id": item["member_id"],
                "category": item["category"],
                "amount": item["paid"],
            }
        )
        allocated += item["paid"]
    remainder = (p["paid"] - allocated).quantize(Decimal("0.01"))
    if remainder != 0:  # tax, tip, receipt-level discounts
        lines.append(
            {
                **base,
                "line_no": 0,
                "member_id": p["owner_member_id"],
                "category": p["category"],
                "amount": remainder,
            }
        )
    return lines


INSERT_LINE = """
INSERT INTO spend_ledger (user_id, member_id, source, source_ref, line_no, txn_date,
                          merchant, category, amount, card_last4)
VALUES (:user_id, :member_id, :source, :source_ref, :line_no, :txn_date,
        :merchant, :category, :amount, :card_last4)
"""


async def project(pg: Postgres, purchase_id: str, p: dict[str, Any]) -> None:
    async with pg.tx() as conn:
        await q_exec(
            conn,
            "DELETE FROM spend_ledger WHERE source='purchase' AND source_ref=:r",
            r=purchase_id,
        )
        for line in ledger_lines(purchase_id, p):
            await q_exec(conn, INSERT_LINE, **line)
        await q_exec(
            conn,
            """UPDATE tracked_items SET active=false, updated_at=now()
                              WHERE purchase_id=:r AND kind='return'""",
            r=purchase_id,
        )
        if p["kind"] == "retail" and p.get("return_by") and not p.get("kept"):
            for item in p["items"]:
                if item.get("url"):
                    await q_exec(
                        conn,
                        """INSERT INTO tracked_items (user_id, member_id, kind, title, url,
                               retailer_domain, sku, baseline_price, purchase_id, return_by)
                           VALUES (:u, :m, 'return', :t, :url, :d, :sku, :b, :r, :rb)""",
                        u=p["user_id"],
                        m=item["member_id"],
                        t=item["name"],
                        url=item["url"],
                        d=_domain(item["url"]),
                        sku=item.get("sku"),
                        b=(item["paid"] / item["qty"]).quantize(Decimal("0.01")),
                        r=purchase_id,
                        rb=p["return_by"],
                    )


def _domain(url: str) -> str | None:
    from urllib.parse import urlsplit

    host = urlsplit(url).hostname
    return host.removeprefix("www.") if host else None


async def create(
    db: AsyncIOMotorDatabase,
    pg: Postgres,
    user_id: str,
    data: dict,
    config: AppConfig,
    member_ids: list[str],
) -> dict:
    p = build_purchase(user_id, data, config, member_ids)
    now = utcnow()
    doc = {"_id": ObjectId(), **p, "created_at": now, "updated_at": now}
    await db[PURCHASES].insert_one(to_mongo(doc))
    purchase_id = str(doc["_id"])
    try:
        await project(pg, purchase_id, p)
    except Exception:
        await db[PURCHASES].delete_one({"_id": doc["_id"]})
        raise
    return serialize(doc)


async def update(
    db: AsyncIOMotorDatabase,
    pg: Postgres,
    user_id: str,
    purchase_id: str,
    data: dict,
    config: AppConfig,
    member_ids: list[str],
) -> dict:
    existing = await _get_raw(db, user_id, purchase_id)
    merged = {**from_mongo(existing), **data}
    # Derived amounts are recomputed unless the caller sets them explicitly.
    for key in ("subtotal", "total", "paid"):
        if data.get(key) in (None, ""):
            merged.pop(key, None)
    if ("purchased_at" in data or "return_days" in data) and not data.get("return_by"):
        merged.pop("return_by", None)
    p = build_purchase(user_id, merged, config, member_ids)
    now = utcnow()
    await db[PURCHASES].update_one(
        {"_id": existing["_id"]}, {"$set": {**to_mongo(p), "updated_at": now}}
    )
    try:
        await project(pg, purchase_id, p)
    except Exception:
        await db[PURCHASES].replace_one({"_id": existing["_id"]}, existing)
        raise
    return serialize(
        {"_id": existing["_id"], **p, "created_at": existing.get("created_at"), "updated_at": now}
    )


async def delete(db: AsyncIOMotorDatabase, pg: Postgres, user_id: str, purchase_id: str) -> None:
    existing = await _get_raw(db, user_id, purchase_id)
    async with pg.tx() as conn:
        await q_exec(
            conn,
            "DELETE FROM spend_ledger WHERE source='purchase' AND source_ref=:r",
            r=purchase_id,
        )
        await q_exec(conn, "DELETE FROM tracked_items WHERE purchase_id=:r", r=purchase_id)
        await q_exec(
            conn,
            "UPDATE card_transactions SET matched_purchase_id=NULL WHERE matched_purchase_id=:r",
            r=purchase_id,
        )
    await db[PURCHASES].delete_one({"_id": existing["_id"]})


async def mark_kept(
    db: AsyncIOMotorDatabase, pg: Postgres, user_id: str, purchase_id: str, kept: bool = True
) -> dict:
    existing = await _get_raw(db, user_id, purchase_id)
    await db[PURCHASES].update_one(
        {"_id": existing["_id"]}, {"$set": {"kept": kept, "updated_at": utcnow()}}
    )
    await pg.execute(
        "UPDATE tracked_items SET active=:a, updated_at=now() "
        "WHERE purchase_id=:r AND kind='return'",
        a=not kept,
        r=purchase_id,
    )
    existing["kept"] = kept
    return serialize(existing)


async def _get_raw(db: AsyncIOMotorDatabase, user_id: str, purchase_id: str) -> dict:
    key = oid(purchase_id)
    doc = await db[PURCHASES].find_one({"_id": key, "user_id": user_id}) if key else None
    if not doc:
        raise NotFound("Purchase not found")
    return doc


async def get(db: AsyncIOMotorDatabase, user_id: str, purchase_id: str) -> dict:
    return serialize(await _get_raw(db, user_id, purchase_id))


async def list_purchases(
    db: AsyncIOMotorDatabase,
    user_id: str,
    *,
    member: str | None = None,
    category: str | None = None,
    store: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    limit: int = 50,
    skip: int = 0,
) -> tuple[list[dict], int]:
    query: dict[str, Any] = {"user_id": user_id}
    if member == "me":
        query["owner_member_id"] = None
    elif member:
        query["owner_member_id"] = member
    if category:
        query["$or"] = [{"category": category}, {"items.category": category}]
    if store:
        query["store"] = {"$regex": _escape(store), "$options": "i"}
    if date_from or date_to:
        rng: dict[str, Any] = {}
        if date_from:
            rng["$gte"] = to_mongo(date_from)
        if date_to:
            rng["$lte"] = to_mongo(date_to)
        query["purchased_at"] = rng
    total = await db[PURCHASES].count_documents(query)
    cursor = db[PURCHASES].find(query).sort([("purchased_at", -1), ("_id", -1)])
    docs = await cursor.skip(skip).limit(limit).to_list(length=limit)
    return [serialize(d) for d in docs], total


def _escape(text: str) -> str:
    import re

    return re.escape(text.strip())


async def open_returns(
    db: AsyncIOMotorDatabase, pg: Postgres, user_id: str, within_days: int = 90
) -> list[dict]:
    start = to_mongo(today())
    end = to_mongo(today() + timedelta(days=within_days))
    docs = (
        await db[PURCHASES]
        .find({"user_id": user_id, "kept": False, "return_by": {"$gte": start, "$lte": end}})
        .sort("return_by", 1)
        .to_list(length=200)
    )
    purchases = [serialize(d) for d in docs]
    if not purchases:
        return []
    ids = [p["id"] for p in purchases]
    rows = await pg.all(
        """SELECT t.purchase_id, t.title, t.baseline_price,
                  (SELECT price FROM price_observations o WHERE o.tracked_item_id = t.id
                   AND o.price IS NOT NULL ORDER BY observed_at DESC LIMIT 1) AS current_price
           FROM tracked_items t WHERE t.kind='return' AND t.purchase_id = ANY(:ids)""",
        ids=ids,
    )
    by_purchase: dict[str, list[dict]] = {}
    for r in rows:
        by_purchase.setdefault(r["purchase_id"], []).append(r)
    for p in purchases:
        tracked = by_purchase.get(p["id"], [])
        drop = Decimal("0.00")
        for t in tracked:
            if t["current_price"] is not None and t["baseline_price"] is not None:
                diff = t["baseline_price"] - t["current_price"]
                if diff > 0:
                    drop += diff
        p["tracked"] = tracked
        p["price_drop"] = drop
        p["days_left"] = (as_date(p["return_by"]) - today()).days
    return purchases


def serialize(doc: dict) -> dict:
    out = from_mongo(dict(doc))
    out["id"] = out.pop("_id")
    for key in ("purchased_at", "return_by"):
        if isinstance(out.get(key), datetime):
            out[key] = out[key].date()
    return out


async def reconcile(db: AsyncIOMotorDatabase, pg: Postgres, config: AppConfig) -> int:
    """Re-project purchases whose ledger rows are missing (nightly)."""
    rows = await pg.all("SELECT DISTINCT source_ref FROM spend_ledger WHERE source='purchase'")
    have = {r["source_ref"] for r in rows}
    fixed = 0
    async for doc in db[PURCHASES].find({}, {"_id": 1}):
        pid = str(doc["_id"])
        if pid not in have:
            full = from_mongo(await db[PURCHASES].find_one({"_id": doc["_id"]}))
            full["purchased_at"] = as_date(full["purchased_at"])
            full["return_by"] = as_date(full.get("return_by"))
            await project(pg, pid, full)
            fixed += 1
    return fixed


async def spend_lines_for(pg: Postgres, purchase_id: str) -> list[dict]:
    async with pg.tx() as conn:
        return await q_all(
            conn, "SELECT * FROM spend_ledger WHERE source_ref=:r ORDER BY line_no", r=purchase_id
        )
