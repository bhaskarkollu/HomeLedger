"""Dashboard, purchases, receipts and spend pages."""

from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.core.deps import WebUserDep
from app.core.errors import DomainError
from app.core.util import local_now, today
from app.services import dashboard
from app.services import incoming as incoming_svc
from app.services import market as market_svc
from app.services import purchases as purchases_svc
from app.services import receipts as receipts_svc
from app.services import statements as statements_svc
from app.services.app_config import CATEGORIES, get_config
from app.services.purchases import PAYMENT_MODES
from app.services.users import member_name_map
from app.web.templating import check_origin, form_dict, render

router = APIRouter(include_in_schema=False)


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _members(user) -> list[dict]:
    return [{"id": "", "name": f"{user.name} (me)"}, {"id": "household", "name": "Household"}] + [
        {"id": m["member_id"], "name": m["name"]} for m in user.doc.get("family", [])
    ]


@router.get("/")
async def home(request: Request, user: WebUserDep, period: str = "month"):
    ctx = request.app.state.ctx
    period = period if period in ("month", "quarter", "year") else "month"
    data = await dashboard.summary(ctx, user, period)  # type: ignore[arg-type]
    await incoming_svc.refresh(ctx, user.id)
    best = await market_svc.best_by_purchase(ctx, [p["id"] for p in data.get("returns", [])])
    return render(
        request,
        "dashboard.html",
        {
            "active": "dashboard",
            "d": data,
            "names": member_name_map(user.doc),
            "pay": await incoming_svc.attention(ctx, user.id),
            "best": best,
            "ret": await market_svc.returnable_now(ctx, user.id),
        },
    )


# ----- purchases --------------------------------------------------------------


@router.get("/purchases")
async def purchases_page(
    request: Request,
    user: WebUserDep,
    member: str | None = None,
    category: str | None = None,
    store: str | None = None,
    page: int = 1,
):
    ctx = request.app.state.ctx
    page = max(page, 1)
    items, total = await purchases_svc.list_purchases(
        ctx.db,
        user.id,
        member=member or None,
        category=category or None,
        store=store or None,
        limit=25,
        skip=(page - 1) * 25,
    )
    returns = await purchases_svc.open_returns(ctx.db, ctx.pg, user.id, within_days=366)
    best = await market_svc.best_by_purchase(ctx, [p["id"] for p in returns])
    recent_receipts = [
        r
        for r in await receipts_svc.list_recent(ctx, user.id, 10)
        if r["status"] not in ("confirmed",)
    ]
    return render(
        request,
        "purchases.html",
        {
            "active": "purchases",
            "items": items,
            "total": total,
            "page": page,
            "pages": (total + 24) // 25,
            "returns": returns,
            "best": best,
            "now": local_now(),
            "receipts": recent_receipts,
            "members": _members(user),
            "names": member_name_map(user.doc),
            "categories": CATEGORIES,
            "f": {"member": member or "", "category": category or "", "store": store or ""},
        },
    )


@router.get("/purchases/new")
async def purchase_new(request: Request, user: WebUserDep):
    return render(
        request,
        "purchase_form.html",
        {
            "active": "purchases",
            "p": {"items": [{}, {}, {}], "purchased_at": today()},
            "members": _members(user),
            "categories": CATEGORIES,
            "payment_modes": PAYMENT_MODES,
            "action": "/purchases/new",
            "title": "Add a purchase",
        },
    )


@router.post("/purchases/new")
async def purchase_create(request: Request, user: WebUserDep):
    ctx = request.app.state.ctx
    form = await form_dict(request)
    try:
        p = await purchases_svc.create(
            ctx.db, ctx.pg, user.id, form, await get_config(ctx.db), user.member_ids()
        )
    except DomainError as exc:
        return render(
            request,
            "purchase_form.html",
            {
                "active": "purchases",
                "p": {**form, "items": form.get("items") or [{}]},
                "members": _members(user),
                "categories": CATEGORIES,
                "payment_modes": PAYMENT_MODES,
                "action": "/purchases/new",
                "title": "Add a purchase",
                "error": exc.detail,
                "errors": exc.errors,
            },
            422,
        )
    return _redirect(f"/purchases/{p['id']}?ok=Purchase+saved")


@router.get("/purchases/{purchase_id}")
async def purchase_detail(request: Request, purchase_id: str, user: WebUserDep):
    ctx = request.app.state.ctx
    p = await purchases_svc.get(ctx.db, user.id, purchase_id)
    tracked = await ctx.pg.all(
        """SELECT * FROM tracked_items WHERE purchase_id=:r AND user_id=:u AND kind='return'
           AND active ORDER BY line_no""",
        r=p["id"],
        u=user.id,
    )
    offers = await market_svc.offers_for_items(ctx, [t["id"] for t in tracked])
    return render(
        request,
        "purchase_detail.html",
        {
            "active": "purchases",
            "p": p,
            "names": member_name_map(user.doc),
            "card": await purchases_svc.card_match_for(ctx.pg, p["id"]),
            "tracked": [{**t, "offers": offers.get(str(t["id"]), [])} for t in tracked],
        },
    )


@router.post("/purchases/{purchase_id}/fix-totals")
async def purchase_fix_totals(request: Request, purchase_id: str, user: WebUserDep):
    ctx = request.app.state.ctx
    form = await form_dict(request)
    try:
        await purchases_svc.fix_totals(
            ctx.db,
            ctx.pg,
            user.id,
            purchase_id,
            form.get("mode", ""),
            await get_config(ctx.db),
            user.member_ids(),
        )
    except DomainError as exc:
        return _redirect(f"/purchases/{purchase_id}?err={quote(exc.detail)}")
    return _redirect(f"/purchases/{purchase_id}?ok=Totals+updated")


@router.post("/purchases/{purchase_id}/check-now")
async def purchase_check_now(request: Request, purchase_id: str, user: WebUserDep):
    ctx = request.app.state.ctx
    await form_dict(request)
    n = await market_svc.check_now(ctx, user.id, purchase_id)
    if n:
        await ctx.jobs.enqueue("notify.market_search")
        await ctx.jobs.enqueue("crawl.dispatch_due")
    msg = "Checking prices now" if n else "Nothing to check: this purchase is out of its window"
    return _redirect(f"/purchases/{purchase_id}?ok={quote(msg)}")


@router.get("/purchases/{purchase_id}/edit")
async def purchase_edit(request: Request, purchase_id: str, user: WebUserDep):
    ctx = request.app.state.ctx
    p = await purchases_svc.get(ctx.db, user.id, purchase_id)
    p["items"] = (p.get("items") or []) + [{}]
    return render(
        request,
        "purchase_form.html",
        {
            "active": "purchases",
            "p": p,
            "members": _members(user),
            "categories": CATEGORIES,
            "payment_modes": PAYMENT_MODES,
            "action": f"/purchases/{purchase_id}/edit",
            "title": "Edit purchase",
        },
    )


@router.post("/purchases/{purchase_id}/edit")
async def purchase_update(request: Request, purchase_id: str, user: WebUserDep):
    ctx = request.app.state.ctx
    form = await form_dict(request)
    form.setdefault("items", [])
    form.setdefault("food_items", [])
    for key in ("subtotal", "total", "paid", "discount_total", "return_by"):
        form.setdefault(key, None)
    try:
        await purchases_svc.update(
            ctx.db, ctx.pg, user.id, purchase_id, form, await get_config(ctx.db), user.member_ids()
        )
    except DomainError as exc:
        return _redirect(f"/purchases/{purchase_id}/edit?err={quote(exc.detail)}")
    return _redirect(f"/purchases/{purchase_id}?ok=Saved")


@router.post("/purchases/{purchase_id}/kept")
async def purchase_kept(request: Request, purchase_id: str, user: WebUserDep):
    ctx = request.app.state.ctx
    form = await form_dict(request)
    kept = form.get("kept", "true") == "true"
    await purchases_svc.mark_kept(ctx.db, ctx.pg, user.id, purchase_id, kept)
    if request.headers.get("HX-Request"):
        return HTMLResponse("")
    return _redirect(form.get("next") or "/purchases?ok=Updated")


@router.post("/purchases/{purchase_id}/delete")
async def purchase_delete(request: Request, purchase_id: str, user: WebUserDep):
    ctx = request.app.state.ctx
    await form_dict(request)
    await purchases_svc.delete(ctx.db, ctx.pg, user.id, purchase_id)
    return _redirect("/purchases?ok=Purchase+deleted")


# ----- receipts ---------------------------------------------------------------


@router.post("/receipts/upload")
async def receipt_upload(
    request: Request, user: WebUserDep, file: UploadFile = File(...), member_id: str = Form("")
):
    check_origin(request)
    ctx = request.app.state.ctx
    data = await file.read(ctx.settings.max_upload_mb * 1024 * 1024 + 1)
    try:
        r = await receipts_svc.upload(
            ctx, user.id, data, file.filename or "receipt", file.content_type, member_id or None
        )
    except DomainError as exc:
        return _redirect(f"/purchases?err={quote(exc.detail)}")
    return _redirect(f"/receipts/{r['id']}")


@router.post("/receipts/link")
async def receipt_link(request: Request, user: WebUserDep):
    ctx = request.app.state.ctx
    form = await form_dict(request)
    try:
        r = await receipts_svc.from_link(
            ctx, user.id, form.get("url", ""), form.get("member_id") or None
        )
    except DomainError as exc:
        return _redirect(f"/purchases?err={quote(exc.detail)}")
    return _redirect(f"/receipts/{r['id']}")


@router.get("/receipts/{receipt_id}")
async def receipt_review(request: Request, receipt_id: str, user: WebUserDep):
    ctx = request.app.state.ctx
    r = await receipts_svc.get(ctx, user.id, receipt_id)
    parsed = r.get("parsed") or {}
    p = {**parsed, "owner_member_id": r.get("member_id") or ""}
    p["items"] = (parsed.get("items") or []) + [{}]
    p["food_items"] = (parsed.get("food_items") or []) + (
        [{}] if parsed.get("kind") == "food" else []
    )
    return render(
        request,
        "receipt_review.html",
        {
            "active": "purchases",
            "r": r,
            "p": p,
            "members": _members(user),
            "categories": CATEGORIES,
            "payment_modes": PAYMENT_MODES,
            "conf": parsed.get("confidence") or {},
        },
    )


@router.get("/receipts/{receipt_id}/status")
async def receipt_status(request: Request, receipt_id: str, user: WebUserDep):
    ctx = request.app.state.ctx
    r = await receipts_svc.get(ctx, user.id, receipt_id)
    if r["status"] in ("parsed", "needs_review", "failed", "confirmed"):
        return Response(status_code=204, headers={"HX-Redirect": f"/receipts/{receipt_id}"})
    return render(request, "partials/receipt_status.html", {"r": r})


@router.get("/receipts/{receipt_id}/file")
async def receipt_file(request: Request, receipt_id: str, user: WebUserDep):
    data, filename, ctype = await receipts_svc.file(request.app.state.ctx, user.id, receipt_id)
    return Response(
        data,
        media_type=ctype,
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=3600",
        },
    )


@router.post("/receipts/{receipt_id}/confirm")
async def receipt_confirm(request: Request, receipt_id: str, user: WebUserDep):
    ctx = request.app.state.ctx
    form = await form_dict(request)
    form.setdefault("items", [])
    form.setdefault("food_items", [])
    try:
        p = await receipts_svc.confirm(ctx, user, receipt_id, form)
    except DomainError as exc:
        return _redirect(f"/receipts/{receipt_id}?err={quote(exc.detail)}")
    return _redirect(f"/purchases/{p['id']}?ok=Receipt+saved+as+a+purchase")


@router.post("/receipts/{receipt_id}/delete")
async def receipt_delete(request: Request, receipt_id: str, user: WebUserDep):
    await form_dict(request)
    await receipts_svc.delete(request.app.state.ctx, user.id, receipt_id)
    return _redirect("/purchases?ok=Receipt+discarded")


# ----- spend & statements -----------------------------------------------------


@router.get("/spend")
async def spend_page(
    request: Request, user: WebUserDep, period: Literal["month", "quarter", "year"] = "month"
):
    ctx = request.app.state.ctx
    start, end = dashboard.period_range(period)
    return render(
        request,
        "spend.html",
        {
            "active": "spend",
            "period": period,
            "spend": await dashboard.spend(ctx, user, period),
            "cards": await statements_svc.spend_by_card(ctx, user.id, start, end),
            "statements": await statements_svc.list_statements(ctx, user.id),
            "txns": await statements_svc.transactions(ctx, user.id, 50),
            "categories": CATEGORIES,
        },
    )


@router.post("/statements/upload")
async def statement_upload(
    request: Request,
    user: WebUserDep,
    file: UploadFile = File(...),
    nickname: str = Form(""),
    card_last4: str = Form(""),
):
    check_origin(request)
    ctx = request.app.state.ctx
    data = await file.read(ctx.settings.max_upload_mb * 1024 * 1024 + 1)
    try:
        await statements_svc.upload(
            ctx, user.id, data, file.filename or "statement", nickname, card_last4
        )
    except DomainError as exc:
        return _redirect(f"/spend?err={quote(exc.detail)}")
    return _redirect("/spend?ok=Statement+queued.+Refresh+in+a+few+seconds")


@router.post("/statements/txn/{txn_id}")
async def statement_recategorize(request: Request, txn_id: str, user: WebUserDep):
    form = await form_dict(request)
    try:
        await statements_svc.recategorize(
            request.app.state.ctx,
            user.id,
            txn_id,
            form.get("category", ""),
            form.get("remember") == "on",
        )
    except DomainError as exc:
        return _redirect(f"/spend?err={quote(exc.detail)}")
    return _redirect("/spend?ok=Category+updated")
