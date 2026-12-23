"""Card statement import, categorisation, receipt matching and spend by card."""

from datetime import timedelta
from decimal import Decimal
from typing import Any

from app.core.context import Ctx
from app.core.errors import NotFound, ValidationFailed
from app.core.util import to_mongo, utcnow
from app.db.mongo import PURCHASES, USERS
from app.db.postgres import q_all, q_exec
from app.ingest import statements as parser
from app.services.app_config import CATEGORIES, get_config


async def upload(
    ctx: Ctx, user_id: str, data: bytes, filename: str, nickname: str | None, card_last4: str | None
) -> dict:
    if not data:
        raise ValidationFailed("The file is empty")
    if len(data) > ctx.settings.max_upload_mb * 1024 * 1024:
        raise ValidationFailed(f"File is larger than {ctx.settings.max_upload_mb} MB")
    is_pdf = data.startswith(b"%PDF")
    ctype = "application/pdf" if is_pdf else "text/csv"
    if (
        not is_pdf
        and b"," not in data[:2000]
        and b";" not in data[:2000]
        and b"\t" not in data[:2000]
    ):
        raise ValidationFailed("Upload a CSV or PDF statement")
    file_id = await ctx.files.put(data, filename or "statement", ctype, user_id)
    last4 = "".join(c for c in (card_last4 or "") if c.isdigit())[-4:] or None
    row = await ctx.pg.one(
        """INSERT INTO card_statements (user_id, issuer, card_last4, nickname, file_id,
                                        filename, status)
           VALUES (:u, NULL, :c, :n, :f, :fn, 'queued') RETURNING id""",
        u=user_id,
        c=last4,
        n=(nickname or "").strip() or None,
        f=file_id,
        fn=(filename or "statement")[:120],
    )
    statement_id = str(row["id"])
    job_id = await ctx.jobs.enqueue("ocr.import_statement", statement_id)
    return {"id": statement_id, "status": "queued", "job_id": job_id}


async def process(ctx: Ctx, statement_id: str) -> dict:
    st = await ctx.pg.one("SELECT * FROM card_statements WHERE id=:i", i=statement_id)
    if not st:
        raise NotFound("Statement not found")
    try:
        data, _, ctype = await ctx.files.get(st["file_id"])
        if ctype == "application/pdf":
            from app.ingest.ocr import pdf_text

            text, _ = pdf_text(data)
            rows = parser.parse_pdf_text(text, utcnow().year)
            issuer = parser.detect_issuer(text)
            last4 = st["card_last4"] or parser.card_last4_from_text(text)
        else:
            text = data[:4000].decode("utf-8", "replace")
            rows = parser.parse_csv(data)
            issuer = parser.detect_issuer(st.get("filename") or "") or parser.detect_issuer(text)
            last4 = st["card_last4"]
        result = await _import_rows(ctx, st, rows, issuer, last4)
        await ctx.pg.execute(
            """UPDATE card_statements SET status='imported', issuer=COALESCE(:iss, issuer),
                   card_last4=COALESCE(:c, card_last4), period_start=:ps, period_end=:pe,
                   txn_count=:n, error=NULL WHERE id=:i""",
            iss=issuer,
            c=last4,
            ps=result["period_start"],
            pe=result["period_end"],
            n=result["imported"],
            i=statement_id,
        )
        return {"id": statement_id, "status": "imported", **result}
    except Exception as exc:  # noqa: BLE001 - surface the reason in the UI
        await ctx.pg.execute(
            "UPDATE card_statements SET status='failed', error=:e WHERE id=:i",
            e=f"{type(exc).__name__}: {exc}"[:300],
            i=statement_id,
        )
        return {"id": statement_id, "status": "failed", "error": str(exc)}


async def _import_rows(
    ctx: Ctx, st: dict, rows: list[dict], issuer: str | None, statement_last4: str | None
) -> dict[str, Any]:
    config = await get_config(ctx.db)
    user = await ctx.db[USERS].find_one({"user_id": st["user_id"]}) or {}
    user_rules: dict[str, str] = user.get("category_rules", {})
    imported = matched = skipped = 0
    dates = [r["txn_date"] for r in rows]
    async with ctx.pg.tx() as conn:
        for r in rows:
            if r["amount"] <= 0:  # payments and refunds are not spend
                skipped += 1
                continue
            last4 = r.get("card_last4") or statement_last4
            merchant = r["merchant"][:200]
            category = _category(merchant, r.get("issuer_category"), user_rules, config)
            h = parser.dedupe_hash(last4, r["txn_date"], r["amount"], merchant)
            purchase_id = await _match(ctx, st["user_id"], last4, r["amount"], r["txn_date"])
            inserted = await q_all(
                conn,
                """INSERT INTO card_transactions (statement_id, user_id, card_last4, txn_date,
                       merchant, amount, category, matched_purchase_id, dedupe_hash)
                   VALUES (:s, :u, :c, :d, :m, :a, :cat, :p, :h)
                   ON CONFLICT (user_id, dedupe_hash) DO NOTHING RETURNING id""",
                s=st["id"],
                u=st["user_id"],
                c=last4,
                d=r["txn_date"],
                m=merchant,
                a=r["amount"],
                cat=category,
                p=purchase_id,
                h=h,
            )
            if not inserted:
                skipped += 1
                continue
            imported += 1
            if purchase_id:
                matched += 1
                continue  # already counted through the purchase
            await q_exec(
                conn,
                """INSERT INTO spend_ledger (user_id, member_id, source, source_ref, line_no,
                       txn_date, merchant, category, amount, card_last4)
                   VALUES (:u, NULL, 'statement', :ref, 0, :d, :m, :cat, :a, :c)""",
                u=st["user_id"],
                ref=str(inserted[0]["id"]),
                d=r["txn_date"],
                m=merchant,
                cat=category,
                a=r["amount"],
                c=last4,
            )
    return {
        "imported": imported,
        "matched": matched,
        "skipped": skipped,
        "period_start": min(dates) if dates else None,
        "period_end": max(dates) if dates else None,
    }


def _category(merchant: str, issuer_cat: str | None, user_rules: dict[str, str], config) -> str:
    lower = merchant.lower()
    for key, cat in user_rules.items():
        if key in lower:
            return cat
    mapped = parser.map_issuer_category(issuer_cat)
    return config.category_for(merchant, mapped or "other")


async def _match(ctx: Ctx, user_id: str, last4: str | None, amount: Decimal, d) -> str | None:
    """Find the purchase a statement line pays for: same amount (±1¢), within 3 days, on
    the same card (or a purchase with no card recorded), not already matched; closest date."""
    lo, hi = to_mongo(d - timedelta(days=3)), to_mongo(d + timedelta(days=3))
    cards = [last4, None] if last4 else [None]
    docs = (
        await ctx.db[PURCHASES]
        .find(
            {
                "user_id": user_id,
                "card_last4": {"$in": cards},
                "payment_mode": {"$in": ["card", "wallet", "other"]},
                "purchased_at": {"$gte": lo, "$lte": hi},
                # ±1 cent as an exact set (works on MongoDB and the test double alike)
                "paid": {"$in": [to_mongo(amount + Decimal(c) / 100) for c in (-1, 0, 1)]},
            },
            {"purchased_at": 1, "card_last4": 1},
        )
        .to_list(length=10)
    )
    if not docs:
        return None
    taken = await ctx.pg.all(
        "SELECT matched_purchase_id FROM card_transactions WHERE matched_purchase_id = ANY(:ids)",
        ids=[str(x["_id"]) for x in docs],
    )
    used = {r["matched_purchase_id"] for r in taken}
    target = to_mongo(d)
    docs = [x for x in docs if str(x["_id"]) not in used]
    docs.sort(key=lambda x: (x.get("card_last4") != last4, abs(x["purchased_at"] - target)))
    return str(docs[0]["_id"]) if docs else None


async def list_statements(ctx: Ctx, user_id: str) -> list[dict]:
    return await ctx.pg.all(
        """SELECT id, issuer, nickname, card_last4, filename, status, error, period_start,
                  period_end, txn_count, imported_at FROM card_statements
           WHERE user_id=:u ORDER BY imported_at DESC LIMIT 50""",
        u=user_id,
    )


async def transactions(ctx: Ctx, user_id: str, limit: int = 100) -> list[dict]:
    return await ctx.pg.all(
        """SELECT id, card_last4, txn_date, merchant, amount, category, matched_purchase_id
           FROM card_transactions WHERE user_id=:u ORDER BY txn_date DESC LIMIT :l""",
        u=user_id,
        l=limit,
    )


async def recategorize(
    ctx: Ctx, user_id: str, txn_id: str, category: str, remember: bool = True
) -> None:
    if category not in CATEGORIES:
        raise ValidationFailed(f"Category must be one of {', '.join(CATEGORIES)}")
    txn = await ctx.pg.one(
        "SELECT * FROM card_transactions WHERE id=:i AND user_id=:u", i=txn_id, u=user_id
    )
    if not txn:
        raise NotFound("Transaction not found")
    async with ctx.pg.tx() as conn:
        await q_exec(
            conn, "UPDATE card_transactions SET category=:c WHERE id=:i", c=category, i=txn_id
        )
        await q_exec(
            conn,
            """UPDATE spend_ledger SET category=:c
                              WHERE source='statement' AND source_ref=:r""",
            c=category,
            r=str(txn_id),
        )
    if remember:
        key = " ".join(txn["merchant"].lower().split()[:2])
        await ctx.db[USERS].update_one(
            {"user_id": user_id},
            {"$set": {f"category_rules.{key}": category, "updated_at": utcnow()}},
        )


async def spend_by_card(ctx: Ctx, user_id: str, date_from, date_to) -> list[dict]:
    return await ctx.pg.all(
        """SELECT COALESCE(card_last4, 'other') AS card, category, SUM(amount) AS total,
                  COUNT(*) AS lines
           FROM spend_ledger WHERE user_id=:u AND txn_date BETWEEN :f AND :t
           GROUP BY 1, 2 ORDER BY 1, total DESC""",
        u=user_id,
        f=date_from,
        t=date_to,
    )
