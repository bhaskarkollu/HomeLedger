"""Notification preferences, your outbox, returns you can still make, and market offers."""

from datetime import UTC

from fastapi import APIRouter, Query
from pydantic import BaseModel

from app.api.v1._common import CRUD_ERRORS, out
from app.core.deps import CtxDep, UserDep
from app.db.mongo import USERS
from app.services import market, notify
from app.services import purchases as purchases_svc
from app.services.app_config import get_config

router = APIRouter(prefix="/notifications", tags=["Notifications"])
returns = APIRouter(tags=["Returns & market"])


class Prefs(BaseModel):
    email: bool = True
    sms: bool = False
    daily: bool = True
    weekly: bool = True
    returns: bool = True
    prices: bool = True
    payments: bool = True
    plans: bool = True


@router.get("/prefs", response_model=Prefs)
async def get_prefs(user: UserDep) -> dict:
    return notify.prefs(user.doc)


@router.put("/prefs", response_model=Prefs)
async def put_prefs(body: Prefs, user: UserDep, ctx: CtxDep) -> dict:
    return await notify.save_prefs(ctx, user.id, body.model_dump())


@router.get("", summary="Emails and texts sent to you (newest first)")
async def mine(user: UserDep, ctx: CtxDep, limit: int = Query(50, le=200)) -> list:
    rows = await notify.outbox(ctx, user.id, limit)
    for r in rows:
        r.pop("html", None)
    return out(rows)


@router.post("/test", summary="Send yourself a test email (and SMS if switched on)")
async def test(user: UserDep, ctx: CtxDep) -> list:
    doc = await ctx.db[USERS].find_one({"user_id": user.id}) or user.doc
    from app.core.util import utcnow

    sent = await notify.send(
        ctx,
        doc,
        kind="test",
        dedupe_key=f"test:{utcnow().isoformat()}",
        subject="HomeLedger test message",
        text="This is a test. Alerts, digests and payment checks will arrive like this.",
        sms=True,
        sms_text="HomeLedger test message.",
        force=True,
    )
    return out([{k: d[k] for k in ("channel", "to", "status", "error")} for d in sent])


@returns.get("/returns/open", summary="Purchases you can still return right now")
async def open_returns(user: UserDep, ctx: CtxDep) -> dict:
    data = await market.returnable_now(ctx, user.id)
    data["as_of"] = data["as_of"].astimezone(UTC)  # the API speaks UTC; screens convert
    best = await market.best_by_purchase(ctx, [p["id"] for p in data["items"]])
    for p in data["items"]:
        p["best_offer"] = best.get(p["id"])
    return out(data)


@returns.get("/purchases/{purchase_id}/market", responses=CRUD_ERRORS)
async def purchase_market(purchase_id: str, user: UserDep, ctx: CtxDep) -> dict:
    p = await purchases_svc.get(ctx.db, user.id, purchase_id)
    items = await ctx.pg.all(
        "SELECT * FROM tracked_items WHERE purchase_id=:r AND user_id=:u AND kind='return' "
        "ORDER BY active DESC, line_no",
        r=p["id"],
        u=user.id,
    )
    offers = await market.offers_for_items(ctx, [i["id"] for i in items])
    return out({"items": [{**i, "offers": offers.get(str(i["id"]), [])} for i in items]})


@returns.post("/purchases/{purchase_id}/check-now", responses=CRUD_ERRORS)
async def check_now(purchase_id: str, user: UserDep, ctx: CtxDep) -> dict:
    n = await market.check_now(ctx, user.id, purchase_id)
    job = await ctx.jobs.enqueue("notify.market_search") if n else None
    price_job = await ctx.jobs.enqueue("crawl.dispatch_due") if n else None
    return {"items": n, "jobs": [j for j in (job, price_job) if j]}


@returns.get("/purchases/{purchase_id}/totals", summary="Totals check for one purchase")
async def totals(purchase_id: str, user: UserDep, ctx: CtxDep) -> dict:
    p = await purchases_svc.get(ctx.db, user.id, purchase_id)
    keys = ("gross", "subtotal", "discount_total", "receipt_discount", "tax", "tax_rate", "tip",
            "total", "paid", "totals_status", "checks")  # fmt: skip
    return out(
        {
            **{k: p.get(k) for k in keys},
            "card_match": await purchases_svc.card_match_for(ctx.pg, p["id"]),
        }
    )


@returns.post("/purchases/{purchase_id}/fix-totals", responses=CRUD_ERRORS)
async def fix_totals(
    purchase_id: str,
    user: UserDep,
    ctx: CtxDep,
    mode: str = Query(..., pattern="^(computed|tax)$"),
) -> dict:
    return out(
        await purchases_svc.fix_totals(
            ctx.db, ctx.pg, user.id, purchase_id, mode, await get_config(ctx.db), user.member_ids()
        )
    )
