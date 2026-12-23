"""Recurring incoming payments page (editable table), the emailed confirm link, and
notification preferences."""

from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.core.deps import WebUserDep
from app.core.errors import DomainError
from app.core.util import as_date, set_timezone, today
from app.db.mongo import USERS
from app.services import incoming as svc
from app.services import notify
from app.services.users import timezone_of
from app.web.templating import check_origin, form_dict, render

router = APIRouter(include_in_schema=False)


def _go(url: str, ok: str | None = None, err: str | None = None) -> RedirectResponse:
    if ok or err:
        url += ("&" if "?" in url else "?") + ("ok=" + quote(ok) if ok else "err=" + quote(err))
    return RedirectResponse(url, status_code=303)


def _row(request: Request, p: dict, edit: bool = False, error: str | None = None, errors=None):
    return render(
        request,
        "partials/payment_row_edit.html" if edit else "partials/payment_row.html",
        {"p": p, "kinds": svc.KINDS, "frequencies": list(svc.FREQUENCIES), "error": error,
         "errors": {".".join(map(str, e["loc"])): e["msg"] for e in (errors or [])}},
    )  # fmt: skip


@router.get("/payments")
async def payments_page(request: Request, user: WebUserDep):
    ctx = request.app.state.ctx
    await svc.refresh(ctx, user.id)
    return render(
        request,
        "payments.html",
        {
            "active": "payments",
            "rows": await svc.list_payments(ctx, user.id),
            "s": await svc.summary(ctx, user.id),
            "kinds": svc.KINDS,
            "frequencies": list(svc.FREQUENCIES),
            "new": {"kind": "rent", "frequency": "monthly", "expected_day": 1,
                    "start_date": today(), "alert_email": True},
            "has_phone": bool(user.doc.get("phone")),
        },
    )  # fmt: skip


@router.get("/payments/new-row")
async def payment_new_row(request: Request, user: WebUserDep, cancel: bool = False):
    if cancel:
        return HTMLResponse("")
    new = {"kind": "rent", "frequency": "monthly", "expected_day": 1, "start_date": today(),
           "alert_email": True}  # fmt: skip
    return _row(request, new, edit=True)


def _checkboxes(form: dict) -> dict:
    """Unchecked boxes are not posted: treat a missing box as off."""
    form.setdefault("alert_email", "false")
    form.setdefault("alert_sms", "false")
    return form


@router.post("/payments")
async def payment_create(request: Request, user: WebUserDep):
    ctx = request.app.state.ctx
    form = _checkboxes(await form_dict(request))
    try:
        p = await svc.create(ctx, user.id, form)
    except DomainError as exc:
        if request.headers.get("HX-Request"):
            return _row(request, {**form, "id": "new"}, True, exc.detail, exc.errors)
        return _go("/payments", err=exc.detail)
    if request.headers.get("HX-Request"):
        resp = _row(request, p)
        resp.headers["HX-Trigger"] = "payments-changed"
        return resp
    return _go("/payments", ok="Payment added")


@router.get("/payments/{payment_id}/row")
async def payment_row(request: Request, payment_id: str, user: WebUserDep, edit: bool = False):
    p = await svc.get(request.app.state.ctx, user.id, payment_id)
    return _row(request, p, edit)


@router.post("/payments/{payment_id}")
async def payment_update(request: Request, payment_id: str, user: WebUserDep):
    ctx = request.app.state.ctx
    form = _checkboxes(await form_dict(request))
    try:
        p = await svc.update(ctx, user.id, payment_id, form)
    except DomainError as exc:
        if request.headers.get("HX-Request"):
            return _row(request, {**form, "id": payment_id}, True, exc.detail, exc.errors)
        return _go("/payments", err=exc.detail)
    if request.headers.get("HX-Request"):
        resp = _row(request, p)
        resp.headers["HX-Trigger"] = "payments-changed"
        return resp
    return _go("/payments", ok="Saved")


@router.post("/payments/{payment_id}/received")
async def payment_received(request: Request, payment_id: str, user: WebUserDep):
    ctx = request.app.state.ctx
    form = await form_dict(request)
    await svc.mark_received(ctx, user.id, payment_id, as_date(form.get("on")))
    if request.headers.get("HX-Request"):
        resp = _row(request, await svc.get(ctx, user.id, payment_id))
        resp.headers["HX-Trigger"] = "payments-changed"
        return resp
    return _go(form.get("next") or "/payments", ok="Marked received")


@router.post("/payments/{payment_id}/not-received")
async def payment_not_received(request: Request, payment_id: str, user: WebUserDep):
    ctx = request.app.state.ctx
    await form_dict(request)
    p = await svc.get(ctx, user.id, payment_id)
    if p.get("cycle_id") and p["state"] not in ("received", "upcoming", "ended"):
        await svc.confirm(ctx, user.id, str(p["cycle_id"]), False, "web")
    if request.headers.get("HX-Request"):
        return _row(request, await svc.get(ctx, user.id, payment_id))
    return _go("/payments", ok="Noted: not received yet")


@router.post("/payments/{payment_id}/delete")
async def payment_delete(request: Request, payment_id: str, user: WebUserDep):
    await form_dict(request)
    await svc.delete(request.app.state.ctx, user.id, payment_id)
    if request.headers.get("HX-Request"):
        resp = HTMLResponse("")
        resp.headers["HX-Trigger"] = "payments-changed"
        return resp
    return _go("/payments", ok="Deleted")


@router.get("/payments/summary")
async def payments_summary(request: Request, user: WebUserDep):
    s = await svc.summary(request.app.state.ctx, user.id)
    return render(request, "partials/payments_summary.html", {"s": s})


# ----- emailed confirm links: no login, the signed link is the proof -----------------


@router.get("/r/pay/{token}")
async def confirm_link(request: Request, token: str):
    ctx = request.app.state.ctx
    try:
        claims = svc.read_token(ctx.settings, token)
        set_timezone(await timezone_of(ctx.db, claims["uid"]))  # the owner's calendar
        c = await svc.cycle_detail(ctx, claims["sub"], claims["uid"])
    except DomainError as exc:
        return render(request, "confirm_payment.html", {"error": exc.detail}, 404)
    if not c:
        return render(request, "confirm_payment.html", {"error": "This payment was removed."}, 404)
    # GET never changes anything (mail scanners open links); the button POSTs.
    return render(request, "confirm_payment.html", {"c": c, "act": claims["act"], "token": token})


@router.post("/r/pay/{token}")
async def confirm_link_post(request: Request, token: str):
    ctx = request.app.state.ctx
    check_origin(request)
    form = await request.form()
    try:
        claims = svc.read_token(ctx.settings, token)
        set_timezone(await timezone_of(ctx.db, claims["uid"]))
        received = str(form.get("received", claims["act"] == "yes")) in ("True", "true", "yes")
        on = as_date(str(form.get("on") or "")) if received else None
        await svc.confirm(ctx, claims["uid"], claims["sub"], received, "email", on)
        c = await svc.cycle_detail(ctx, claims["sub"], claims["uid"])
    except DomainError as exc:
        return render(request, "confirm_payment.html", {"error": exc.detail}, 404)
    return render(request, "confirm_payment.html", {"c": c, "done": True, "received": received})


# ----- notification preferences -----------------------------------------------------


@router.post("/profile/notifications")
async def notifications_save(request: Request, user: WebUserDep):
    ctx = request.app.state.ctx
    form = await form_dict(request)
    await notify.save_prefs(ctx, user.id, form)
    if form.get("phone") is not None:
        phone = str(form.get("phone") or "").strip() or None
        if phone and not notify.e164(phone):
            return _go("/profile#notifications", err="That phone number doesn't look right")
        from app.core.util import utcnow

        await ctx.db[USERS].update_one(
            {"user_id": user.id},
            {"$set": {"phone": phone, "phone_e164": notify.e164(phone), "updated_at": utcnow()}},
        )
    return _go("/profile#notifications", ok="Notification settings saved")


@router.post("/profile/notifications/test")
async def notifications_test(request: Request, user: WebUserDep):
    ctx = request.app.state.ctx
    await form_dict(request)
    from app.core.util import utcnow

    doc = await ctx.db[USERS].find_one({"user_id": user.id}) or user.doc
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
    if not sent:
        return _go("/profile#notifications", err="Nothing sent: add an email or phone first")
    summary = ", ".join(f"{d['channel']} {d['status']}" for d in sent)
    return _go("/profile#notifications", ok=f"Test: {summary}")
