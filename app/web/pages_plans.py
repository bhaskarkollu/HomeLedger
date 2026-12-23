"""Plans (events, policies), watchlist, family, profile, alerts and admin pages."""

from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.core.deps import WebAdminDep, WebUserDep
from app.core.errors import DomainError
from app.services import admin as admin_svc
from app.services import alerts as alerts_svc
from app.services import notify
from app.services import plans as plans_svc
from app.services import users as users_service
from app.services import watchlist as watch_svc
from app.services.app_config import AppConfig, get_config, save_config
from app.services.users import HOBBIES, RELATIONSHIPS, VACATION_STYLES, member_name_map
from app.web.templating import form_dict, render

router = APIRouter(include_in_schema=False)


def _go(url: str, ok: str | None = None, err: str | None = None) -> RedirectResponse:
    if ok:
        url += ("&" if "?" in url else "?") + "ok=" + quote(ok)
    if err:
        url += ("&" if "?" in url else "?") + "err=" + quote(err)
    return RedirectResponse(url, status_code=303)


def _members(user) -> list[dict]:
    return [{"id": m["member_id"], "name": m["name"]} for m in user.doc.get("family", [])]


# ----- plans ------------------------------------------------------------------


@router.get("/plans")
async def plans_page(request: Request, user: WebUserDep):
    ctx = request.app.state.ctx
    return render(
        request,
        "plans.html",
        {
            "active": "plans",
            "events": await plans_svc.list_events(ctx, user.id),
            "policies": await plans_svc.list_policies(ctx, user.id),
            "members": _members(user),
            "names": member_name_map(user.doc),
            "event_kinds": plans_svc.EVENT_KINDS,
            "policy_kinds": plans_svc.POLICY_KINDS,
            "cycles": plans_svc.CYCLES,
        },
    )


@router.post("/events/new")
async def event_new(request: Request, user: WebUserDep):
    form = await form_dict(request)
    try:
        await plans_svc.create_event(request.app.state.ctx, user.id, form, user.member_ids())
    except DomainError as exc:
        return _go("/plans", err=exc.detail)
    return _go("/plans", ok="Event added")


@router.post("/events/{event_id}/delete")
async def event_delete(request: Request, event_id: str, user: WebUserDep):
    await form_dict(request)
    await plans_svc.delete_event(request.app.state.ctx, user.id, event_id)
    return _go("/plans", ok="Event deleted")


@router.post("/events/{event_id}/items")
async def event_item_new(request: Request, event_id: str, user: WebUserDep):
    form = await form_dict(request)
    try:
        await plans_svc.add_event_item(request.app.state.ctx, user.id, event_id, form)
    except DomainError as exc:
        return _go("/plans", err=exc.detail)
    return _go("/plans", ok="Item added")


@router.post("/events/items/{item_id}/delete")
async def event_item_delete(request: Request, item_id: str, user: WebUserDep):
    await form_dict(request)
    await plans_svc.delete_event_item(request.app.state.ctx, user.id, item_id)
    return _go("/plans", ok="Item removed")


@router.post("/policies/new")
async def policy_new(request: Request, user: WebUserDep):
    form = await form_dict(request)
    try:
        await plans_svc.create_policy(request.app.state.ctx, user.id, form)
    except DomainError as exc:
        return _go("/plans", err=exc.detail)
    return _go("/plans", ok="Policy added")


@router.post("/policies/{policy_id}/delete")
async def policy_delete(request: Request, policy_id: str, user: WebUserDep):
    await form_dict(request)
    await plans_svc.delete_policy(request.app.state.ctx, user.id, policy_id)
    return _go("/plans", ok="Policy deleted")


# ----- watchlist --------------------------------------------------------------


@router.get("/watchlist")
async def watchlist_page(request: Request, user: WebUserDep):
    ctx = request.app.state.ctx
    return render(
        request,
        "watchlist.html",
        {
            "active": "watchlist",
            "items": await watch_svc.list_items(ctx, user.id),
            "members": _members(user),
            "names": member_name_map(user.doc),
        },
    )


@router.post("/watchlist/new")
async def watch_new(request: Request, user: WebUserDep):
    form = await form_dict(request)
    try:
        await watch_svc.add(request.app.state.ctx, user.id, form, user.member_ids())
    except DomainError as exc:
        return _go("/watchlist", err=exc.detail)
    return _go("/watchlist", ok="Watching. The first price check runs within 5 minutes")


@router.post("/watchlist/{item_id}/delete")
async def watch_delete(request: Request, item_id: str, user: WebUserDep):
    await form_dict(request)
    await watch_svc.remove(request.app.state.ctx, user.id, item_id)
    return _go("/watchlist", ok="Removed")


@router.post("/watchlist/{item_id}/price")
async def watch_price(request: Request, item_id: str, user: WebUserDep):
    form = await form_dict(request)
    try:
        await watch_svc.record_manual_price(
            request.app.state.ctx, user.id, item_id, form.get("price", "")
        )
    except DomainError as exc:
        return _go("/watchlist", err=exc.detail)
    return _go("/watchlist", ok="Price recorded")


# ----- family & profile ---------------------------------------------------------


@router.get("/family")
async def family_page(request: Request, user: WebUserDep):
    return render(
        request,
        "family.html",
        {
            "active": "family",
            "family": user.doc.get("family", []),
            "relationships": RELATIONSHIPS,
            "invite_url": request.query_params.get("invite_url"),
        },
    )


@router.post("/family/add")
async def family_add(request: Request, user: WebUserDep):
    form = await form_dict(request)
    nxt = form.get("next") if str(form.get("next", "")).startswith("/") else "/family"
    try:
        member = await users_service.add_member(request.app.state.ctx.db, user.id, form)
        if form.get("invite") == "on":
            raw, _ = await users_service.create_invite(
                request.app.state.ctx.db,
                request.app.state.ctx.settings,
                user.id,
                member["member_id"],
            )
            link = str(request.base_url).rstrip("/") + f"/register?invite={raw}"
            return _go(f"/family?invite_url={quote(link)}", ok=f"{member['name']} added")
    except DomainError as exc:
        return _go(nxt, err=exc.detail)
    return _go(nxt, ok="Family member added")


@router.post("/family/{member_id}/delete")
async def family_delete(request: Request, member_id: str, user: WebUserDep):
    await form_dict(request)
    await users_service.delete_member(request.app.state.ctx.db, user.id, member_id)
    return _go("/family", ok="Removed")


@router.post("/family/{member_id}/invite")
async def family_invite(request: Request, member_id: str, user: WebUserDep):
    await form_dict(request)
    ctx = request.app.state.ctx
    raw, _ = await users_service.create_invite(ctx.db, ctx.settings, user.id, member_id)
    link = str(request.base_url).rstrip("/") + f"/register?invite={raw}"
    return _go(f"/family?invite_url={quote(link)}", ok="Invite link created (valid 7 days)")


@router.get("/profile")
async def profile_page(request: Request, user: WebUserDep):
    return render(
        request,
        "profile.html",
        {
            "active": "profile",
            "doc": user.doc,
            "hobbies": HOBBIES,
            "vacation_styles": VACATION_STYLES,
            "prefs": notify.prefs(user.doc),
            "messages": await notify.outbox(request.app.state.ctx, user.id, 10),
            "email_ready": notify.email_configured(request.app.state.ctx.settings),
            "sms_ready": notify.sms_configured(request.app.state.ctx.settings),
        },
    )


@router.post("/profile")
async def profile_save(request: Request, user: WebUserDep):
    form = await form_dict(request)
    form.setdefault("hobbies", [])
    form.setdefault("vacation_styles", [])
    try:
        await users_service.update_profile(request.app.state.ctx.db, user.id, form)
    except DomainError as exc:
        return _go("/profile", err=exc.detail)
    return _go("/profile", ok="Profile saved")


# ----- alerts -----------------------------------------------------------------


@router.get("/alerts")
async def alerts_page(request: Request, user: WebUserDep):
    ctx = request.app.state.ctx
    return render(
        request,
        "alerts.html",
        {"active": "alerts", "alerts": await alerts_svc.list_alerts(ctx, user.id)},
    )


@router.post("/alerts/{alert_id}/dismiss")
async def alert_dismiss(request: Request, alert_id: str, user: WebUserDep):
    await form_dict(request)
    await alerts_svc.dismiss(request.app.state.ctx, user.id, alert_id)
    if request.headers.get("HX-Request"):
        return HTMLResponse("")
    return _go(request.headers.get("referer", "/alerts").split("?")[0] or "/alerts")


# ----- admin ------------------------------------------------------------------


@router.get("/admin")
async def admin_page(request: Request, user: WebAdminDep):
    ctx = request.app.state.ctx
    config = await get_config(ctx.db)
    return render(
        request,
        "admin.html",
        {
            "active": "admin",
            "config": config,
            "users": await admin_svc.list_users(ctx),
            "stats": await admin_svc.stats(ctx),
            "policies_text": "\n".join(f"{k} = {v}" for k, v in config.return_policies.items()),
            "merchants_text": "\n".join(
                f"{k} = {v}" for k, v in config.merchant_categories.items()
            ),
            "feeds_text": "\n".join(str(u) for u in config.deal_feeds),
            "sources_text": "\n".join(
                ("" if src.enabled else "# ")
                + f"{src.name} = "
                + (f"api:{src.api}" if src.api else (src.search_url or ""))
                for src in config.market.sources
            ),
            "outbox": await notify.outbox(ctx, None, 30),
            "channels": {
                "Email (SMTP)": notify.email_configured(ctx.settings),
                "SMS (Twilio)": notify.sms_configured(ctx.settings),
                "Email replies (IMAP)": bool(ctx.settings.imap_host),
            },
            "tz": ctx.settings.app_timezone,
        },
    )


def _sources(text: str) -> list[dict]:
    """'Name = https://shop.example/search?q={q}' or 'Name = api:bestbuy'; '#' disables."""
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        enabled = not line.startswith("#")
        line = line.lstrip("# ").strip()
        if "=" not in line:
            continue
        name, target = (x.strip() for x in line.split("=", 1))
        if not name or not target:
            continue
        if target.startswith("api:"):
            out.append({"name": name, "api": target[4:].strip(), "enabled": enabled})
        else:
            if "{q}" not in target or not target.startswith(("http://", "https://")):
                raise ValueError(f"{name}: search URL must start with http(s) and contain {{q}}")
            out.append({"name": name, "search_url": target, "enabled": enabled})
    return out


def _kv_lines(text: str, cast=str) -> dict:
    out = {}
    for line in (text or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            if k.strip():
                out[k.strip().lower()] = cast(v.strip())
    return out


@router.post("/admin/config")
async def admin_config_save(request: Request, user: WebAdminDep):
    ctx = request.app.state.ctx
    form = await form_dict(request)
    current = (await get_config(ctx.db)).model_dump(mode="json")
    try:
        data = {
            **current,
            "return_policy_default_days": int(form.get("return_policy_default_days", 30)),
            "return_policies": _kv_lines(form.get("return_policies", ""), int),
            "merchant_categories": _kv_lines(form.get("merchant_categories", "")),
            "deal_feeds": [
                u.strip() for u in (form.get("deal_feeds") or "").splitlines() if u.strip()
            ],
            "crawl": {k: int(form.get(f"crawl_{k}", v)) for k, v in current["crawl"].items()},
            "price_drop": {
                "min_abs": float(form.get("pd_min_abs", 2)),
                "min_pct": float(form.get("pd_min_pct", 3)),
            },
            "reminders": {
                k: [int(x) for x in str(form.get(f"rem_{k}", "")).split(",") if x.strip().isdigit()]
                for k in ("return_days", "renewal_days", "event_days")
            },
            "flags": {k: form.get(f"flag_{k}") == "on" for k in current["flags"]},
            "notifications": {
                **current["notifications"],
                "digest_hour": int(form.get("n_digest_hour", 8)),
                "weekly_day": form.get("n_weekly_day", "mon"),
                "payment_prompt_hour": int(form.get("n_payment_prompt_hour", 9)),
                "payment_followup_days": int(form.get("n_payment_followup_days", 7)),
                "active_user_days": int(form.get("n_active_user_days", 60)),
            },
            "market": {
                **current["market"],
                "interval_h": int(form.get("m_interval_h", 24)),
                "final_days_interval_h": int(form.get("m_final_days_interval_h", 8)),
                "similar_threshold": float(form.get("m_similar_threshold", 0.55)),
                "similar_min_saving_pct": float(form.get("m_similar_min_saving_pct", 10)),
                "max_results_per_source": int(form.get("m_max_results_per_source", 8)),
                "sources": _sources(form.get("m_sources", "")),
            },
        }
        await save_config(ctx.db, AppConfig.model_validate(data), user.id)
    except (ValueError, DomainError) as exc:
        return _go("/admin", err=f"Not saved: {str(exc)[:200]}")
    return _go("/admin", ok="Configuration saved")


@router.post("/admin/users/{user_id}")
async def admin_user_update(request: Request, user_id: str, user: WebAdminDep):
    form = await form_dict(request)
    data = {k: v for k, v in form.items() if k in ("role", "disabled", "new_password") and v != ""}
    try:
        await admin_svc.update_user(request.app.state.ctx, user.id, user_id, data)
    except DomainError as exc:
        return _go("/admin", err=exc.detail)
    return _go("/admin", ok="User updated")


@router.post("/admin/run/{task}")
async def admin_run(request: Request, task: str, user: WebAdminDep):
    await form_dict(request)
    names = {
        "dispatch_due": "crawl.dispatch_due",
        "ingest_results": "crawl.ingest_results",
        "reminders": "crawl.reminders",
        "deal_feeds": "crawl.dispatch_deal_feeds",
        "reconcile": "crawl.reconcile_ledger",
        "market_search": "notify.market_search",
        "deliver_alerts": "notify.deliver_alerts",
        "digests": "notify.digests",
        "incoming_payments": "notify.incoming_payments",
        "poll_inbox": "notify.poll_inbox",
    }
    if task not in names:
        return _go("/admin", err="Unknown task")
    await request.app.state.ctx.jobs.enqueue(names[task])
    return _go("/admin", ok=f"Queued {task}")
