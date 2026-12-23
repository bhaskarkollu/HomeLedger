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
from app.ingest.totals import allocate
from app.ingest.totals import reconcile as reconcile_totals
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
                "taxable": str(raw.get("taxable", True)).lower() not in ("false", "0", "no", "off"),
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

    net_lines = sum((i["paid"] for i in items), Decimal("0.00")) + sum(
        (f["paid"] for f in food_items), Decimal("0.00")
    )
    item_discounts = discounts
    receipt_discount = abs(money(data.get("discount_total")) or Decimal("0.00"))
    extra = receipt_discount - item_discounts if receipt_discount > item_discounts else Decimal(0)
    discounts = item_discounts + extra
    has_lines = bool(items or food_items)
    taxable_mask = [i["taxable"] for i in items]
    taxable_base = (
        sum((i["paid"] for i in items if i["taxable"]), Decimal("0.00"))
        if items and not all(taxable_mask)
        else None
    )
    rec = reconcile_totals(
        net_lines,
        has_items=has_lines,
        subtotal=money(data.get("subtotal"), None)
        if not has_lines or data.get("subtotal")
        else None,
        receipt_discount=extra,
        tax=money(data.get("tax"), None),
        tip=money(data.get("tip"), None),
        total=money(data.get("total"), None),
        paid=money(data.get("paid"), None),
        taxable_base=taxable_base,
    )
    tax = rec.tax or Decimal("0.00")
    tip = rec.tip or Decimal("0.00")
    subtotal = rec.subtotal if rec.subtotal is not None else gross
    total = rec.total if rec.total is not None else Decimal("0.00")
    if not has_lines and total <= 0:
        raise ValidationFailed("Add at least one item or a total amount")
    paid_total = rec.paid if rec.paid is not None else total

    # Spread tax and receipt-level discounts over the item lines (exact to the cent), so
    # spend per family member and category includes their share of tax and coupons.
    if items:
        amounts = [i["paid"] for i in items]
        tax_shares = allocate(amounts, tax, taxable_mask)
        disc_shares = allocate(amounts, extra)
        for item, t_share, d_share in zip(items, tax_shares, disc_shares, strict=True):
            item["tax"] = t_share
            item["alloc_discount"] = d_share
            item["net"] = (item["paid"] - d_share + t_share).quantize(Decimal("0.01"))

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
    if has_lines and any(c.code in ("total", "items_subtotal") and not c.ok for c in rec.checks):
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
        "gross": gross,
        "subtotal": subtotal,
        "tax": tax,
        "tax_rate": rec.tax_rate,
        "tip": tip,
        "discount_total": discounts,
        "receipt_discount": extra,
        "checks": rec.checks_json(),
        "totals_status": rec.status,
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
        amount = item.get("net", item["paid"])  # includes the line's share of tax and coupons
        lines.append(
            {
                **base,
                "line_no": item["line_no"],
                "member_id": item["member_id"],
                "category": item["category"],
                "amount": amount,
            }
        )
        allocated += amount
    remainder = (p["paid"] - allocated).quantize(Decimal("0.01"))
    if remainder != 0:  # tip, split tender, or totals that don't reconcile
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
        await sync_return_tracking(conn, purchase_id, p)


async def sync_return_tracking(conn, purchase_id: str, p: dict[str, Any]) -> None:
    """One tracked item per purchase line while it can still be returned.

    Lines with a product link also get price checks on that page; every line gets a
    market search (same or similar product elsewhere). Rows are updated in place by
    (purchase_id, line_no) so price history and market offers survive edits."""
    returnable = (
        p["kind"] == "retail"
        and p.get("return_by")
        and not p.get("kept")
        and p["return_by"] >= today()
    )
    keep: list[int] = []
    if returnable:
        for item in p["items"]:
            fields = {
                "u": p["user_id"],
                "m": item["member_id"],
                "t": item["name"],
                "url": item.get("url"),
                "d": _domain(item["url"]) if item.get("url") else None,
                "sku": item.get("sku") or item.get("item_number"),
                "b": (item["paid"] / (item["qty"] or 1)).quantize(Decimal("0.01")),
                "r": purchase_id,
                "rb": p["return_by"],
                "ln": item["line_no"],
                "q": item["name"],
            }
            updated = await q_all(
                conn,
                """UPDATE tracked_items SET member_id=:m, title=:t, url=:url,
                       retailer_domain=:d, sku=:sku, baseline_price=:b, return_by=:rb,
                       market_query=:q, active=true,
                       next_check_at = CASE WHEN url IS DISTINCT FROM :url THEN now()
                                            ELSE next_check_at END
                   WHERE purchase_id=:r AND kind='return' AND line_no=:ln AND user_id=:u
                   RETURNING id""",
                **fields,
            )
            if not updated:
                await q_exec(
                    conn,
                    """INSERT INTO tracked_items (user_id, member_id, kind, title, url,
                           retailer_domain, sku, baseline_price, purchase_id, return_by,
                           line_no, market_query)
                       VALUES (:u, :m, 'return', :t, :url, :d, :sku, :b, :r, :rb, :ln, :q)""",
                    **fields,
                )
            keep.append(item["line_no"])
    await q_exec(
        conn,
        """UPDATE tracked_items SET active=false
           WHERE purchase_id=:r AND kind='return' AND active
             AND (line_no IS NULL OR NOT (line_no = ANY(:keep)))""",
        r=purchase_id,
        keep=keep,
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
    match = await match_card_txn(pg, purchase_id, p)
    if match and not p.get("card_last4") and match.get("card_last4"):
        await db[PURCHASES].update_one(
            {"_id": doc["_id"]}, {"$set": {"card_last4": match["card_last4"]}}
        )
        doc["card_last4"] = match["card_last4"]
    return serialize(doc)


MATCH_SQL = """
UPDATE card_transactions SET matched_purchase_id = :r
WHERE id = (
  SELECT id FROM card_transactions
  WHERE user_id = :u AND matched_purchase_id IS NULL
    AND amount BETWEEN CAST(:lo AS numeric) AND CAST(:hi AS numeric)
    AND txn_date BETWEEN CAST(:d1 AS date) AND CAST(:d2 AS date)
    AND (CAST(:l4 AS text) IS NULL OR card_last4 = CAST(:l4 AS text))
  ORDER BY abs(txn_date - CAST(:d AS date)), id
  LIMIT 1 FOR UPDATE SKIP LOCKED)
RETURNING id, card_last4, txn_date, merchant, amount
"""


async def match_card_txn(pg: Postgres, purchase_id: str, p: dict[str, Any]) -> dict | None:
    """Link a new purchase to an unmatched card-statement line (same amount ±1¢, ±3 days,
    same card if known) and drop that line's own ledger row so it isn't counted twice."""
    if p.get("payment_mode") not in ("card", "wallet", "other") or not p.get("paid"):
        return None
    d = p["purchased_at"]
    async with pg.tx() as conn:
        rows = await q_all(
            conn,
            MATCH_SQL,
            r=purchase_id,
            u=p["user_id"],
            lo=p["paid"] - Decimal("0.01"),
            hi=p["paid"] + Decimal("0.01"),
            d1=d - timedelta(days=3),
            d2=d + timedelta(days=3),
            d=d,
            l4=p.get("card_last4"),
        )
        if not rows:
            return None
        await q_exec(
            conn,
            "DELETE FROM spend_ledger WHERE source='statement' AND source_ref=:t",
            t=str(rows[0]["id"]),
        )
    return rows[0]


async def card_match_for(pg: Postgres, purchase_id: str) -> dict | None:
    return await pg.one(
        """SELECT t.id, t.card_last4, t.txn_date, t.merchant, t.amount, s.issuer, s.nickname
           FROM card_transactions t LEFT JOIN card_statements s ON s.id = t.statement_id
           WHERE t.matched_purchase_id = :r LIMIT 1""",
        r=purchase_id,
    )


async def fix_totals(
    db: AsyncIOMotorDatabase,
    pg: Postgres,
    user_id: str,
    purchase_id: str,
    mode: str,
    config: AppConfig,
    member_ids: list[str],
) -> dict:
    """Resolve a totals warning: 'computed' trusts the item lines and tax (total and paid
    are recalculated); 'tax' trusts the printed total and works the tax out from it."""
    existing = serialize(await _get_raw(db, user_id, purchase_id))
    if mode == "computed":
        data: dict[str, Any] = {"total": None, "paid": None, "subtotal": None}
    elif mode == "tax":
        data = {"tax": None, "subtotal": None, "total": str(existing["total"])}
        data["paid"] = str(existing["paid"]) if existing["paid"] <= existing["total"] else None
    else:
        raise ValidationFailed("mode must be computed or tax")
    return await update(db, pg, user_id, purchase_id, data, config, member_ids)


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
    if "tax" in data and data["tax"] in (None, ""):
        merged.pop("tax", None)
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
        """SELECT t.id, t.purchase_id, t.title, t.url, t.line_no, t.baseline_price,
                  (SELECT price FROM price_observations o WHERE o.tracked_item_id = t.id
                   AND o.price IS NOT NULL ORDER BY observed_at DESC LIMIT 1) AS current_price
           FROM tracked_items t WHERE t.kind='return' AND t.active
             AND t.purchase_id = ANY(:ids)
           ORDER BY t.url IS NULL, t.line_no""",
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
