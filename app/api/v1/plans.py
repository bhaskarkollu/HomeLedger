"""Events, policies, watchlist, alerts, dashboard, jobs and admin."""

from typing import Any, Literal

from fastapi import APIRouter, Body, Query, status

from app.api.v1._common import AUTH_ERRORS, CRUD_ERRORS, out
from app.core.deps import AdminDep, CtxDep, UserDep
from app.services import admin as admin_svc
from app.services import alerts as alerts_svc
from app.services import dashboard as dash_svc
from app.services import plans as plans_svc
from app.services import watchlist as watch_svc
from app.services.app_config import AppConfig, get_config, save_config

events = APIRouter(prefix="/events", tags=["Events"])
policies = APIRouter(prefix="/policies", tags=["Policies"])
watch = APIRouter(prefix="/watchlist", tags=["Watchlist"])
alerts = APIRouter(prefix="/alerts", tags=["Alerts"])
dashboard = APIRouter(prefix="/dashboard", tags=["Dashboard"])
jobs = APIRouter(prefix="/jobs", tags=["Meta"])
admin = APIRouter(prefix="/admin", tags=["Admin"])

EVENT_EXAMPLE = {
    "title": "Maya's 10th birthday",
    "kind": "birthday",
    "event_date": "2026-12-28",
    "member_ids": [],
    "budget": "200",
}
POLICY_EXAMPLE = {
    "kind": "auto",
    "provider": "GEICO",
    "premium": "812",
    "cycle": "semiannual",
    "expiry_date": "2027-01-09",
    "auto_renew": True,
}


# ----- events -----------------------------------------------------------------


@events.get("", summary="Upcoming events with purchase lists", responses=CRUD_ERRORS)
async def list_events(
    user: UserDep, ctx: CtxDep, days: int | None = Query(None, ge=1, le=730)
) -> list:
    return out(await plans_svc.list_events(ctx, user.id, days))


@events.post(
    "", status_code=status.HTTP_201_CREATED, summary="Create an event", responses=CRUD_ERRORS
)
async def create_event(
    user: UserDep, ctx: CtxDep, body: dict[str, Any] = Body(examples=[EVENT_EXAMPLE])
) -> dict:
    return out(await plans_svc.create_event(ctx, user.id, body, user.member_ids()))


@events.put("/{event_id}", summary="Update an event", responses=CRUD_ERRORS)
async def update_event(
    event_id: str, user: UserDep, ctx: CtxDep, body: dict[str, Any] = Body(examples=[EVENT_EXAMPLE])
) -> dict:
    return out(await plans_svc.update_event(ctx, user.id, event_id, body, user.member_ids()))


@events.delete(
    "/{event_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete an event",
    responses=CRUD_ERRORS,
)
async def delete_event(event_id: str, user: UserDep, ctx: CtxDep) -> None:
    await plans_svc.delete_event(ctx, user.id, event_id)


@events.post(
    "/{event_id}/items",
    status_code=status.HTTP_201_CREATED,
    summary="Add an item to an event's purchase list",
    description="With a product `url`, the item is price-tracked by the crawler sandbox.",
    responses=CRUD_ERRORS,
)
async def add_item(
    event_id: str,
    user: UserDep,
    ctx: CtxDep,
    body: dict[str, Any] = Body(
        examples=[
            {
                "title": "LEGO Botanicals",
                "url": "https://example.com/p/lego",
                "budget": "60",
                "target_price": "45",
            }
        ]
    ),
) -> dict:
    return out(await plans_svc.add_event_item(ctx, user.id, event_id, body))


@events.delete(
    "/items/{item_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove an event item",
    responses=CRUD_ERRORS,
)
async def delete_item(item_id: str, user: UserDep, ctx: CtxDep) -> None:
    await plans_svc.delete_event_item(ctx, user.id, item_id)


# ----- policies ---------------------------------------------------------------


@policies.get("", summary="Insurance policies and subscriptions", responses=CRUD_ERRORS)
async def list_policies(user: UserDep, ctx: CtxDep) -> list:
    return out(await plans_svc.list_policies(ctx, user.id))


@policies.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Add a policy or subscription",
    responses=CRUD_ERRORS,
)
async def create_policy(
    user: UserDep, ctx: CtxDep, body: dict[str, Any] = Body(examples=[POLICY_EXAMPLE])
) -> dict:
    return out(await plans_svc.create_policy(ctx, user.id, body))


@policies.put("/{policy_id}", summary="Update a policy", responses=CRUD_ERRORS)
async def update_policy(
    policy_id: str,
    user: UserDep,
    ctx: CtxDep,
    body: dict[str, Any] = Body(examples=[POLICY_EXAMPLE]),
) -> dict:
    return out(await plans_svc.update_policy(ctx, user.id, policy_id, body))


@policies.delete(
    "/{policy_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a policy",
    responses=CRUD_ERRORS,
)
async def delete_policy(policy_id: str, user: UserDep, ctx: CtxDep) -> None:
    await plans_svc.delete_policy(ctx, user.id, policy_id)


# ----- watchlist --------------------------------------------------------------


@watch.get("", summary="Watched items with prices and advice", responses=CRUD_ERRORS)
async def list_watch(user: UserDep, ctx: CtxDep) -> list:
    items = await watch_svc.list_items(ctx, user.id)
    for i in items:
        i.pop("series", None)
    return out(items)


@watch.post("", status_code=status.HTTP_201_CREATED, summary="Watch an item", responses=CRUD_ERRORS)
async def add_watch(
    user: UserDep,
    ctx: CtxDep,
    body: dict[str, Any] = Body(
        examples=[
            {
                "title": "iPad Air 11",
                "url": "https://example.com/p/ipad-air",
                "target_price": "499",
                "stores": "Best Buy, Costco",
            }
        ]
    ),
) -> dict:
    return out(await watch_svc.add(ctx, user.id, body, user.member_ids()))


@watch.delete(
    "/{item_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Stop watching",
    responses=CRUD_ERRORS,
)
async def delete_watch(item_id: str, user: UserDep, ctx: CtxDep) -> None:
    await watch_svc.remove(ctx, user.id, item_id)


@watch.get("/{item_id}/prices", summary="Price history (180 days)", responses=CRUD_ERRORS)
async def prices(item_id: str, user: UserDep, ctx: CtxDep) -> list:
    return out(await watch_svc.prices(ctx, user.id, item_id))


@watch.post(
    "/{item_id}/prices",
    status_code=status.HTTP_201_CREATED,
    summary="Record a price by hand",
    responses=CRUD_ERRORS,
)
async def manual_price(
    item_id: str,
    user: UserDep,
    ctx: CtxDep,
    body: dict[str, str] = Body(examples=[{"price": "479.00"}]),
) -> dict:
    await watch_svc.record_manual_price(ctx, user.id, item_id, body.get("price", ""))
    return {"ok": True}


@watch.get("/{item_id}/advice", summary="Buy now / wait advice", responses=CRUD_ERRORS)
async def advice(item_id: str, user: UserDep, ctx: CtxDep) -> dict:
    a = await watch_svc.advice_for(ctx, user.id, item_id)
    return {"action": a.action, "reason": a.reason}


# ----- alerts -----------------------------------------------------------------


@alerts.get("", summary="Alerts", responses=AUTH_ERRORS)
async def list_alerts(
    user: UserDep,
    ctx: CtxDep,
    status_: Literal["open", "dismissed", "done"] = Query("open", alias="status"),
) -> list:
    return out(await alerts_svc.list_alerts(ctx, user.id, status_))


@alerts.post("/{alert_id}/dismiss", summary="Dismiss an alert", responses=CRUD_ERRORS)
async def dismiss(alert_id: str, user: UserDep, ctx: CtxDep) -> dict:
    await alerts_svc.dismiss(ctx, user.id, alert_id)
    return {"ok": True}


# ----- dashboard --------------------------------------------------------------


@dashboard.get("/summary", summary="Everything on the dashboard in one call", responses=AUTH_ERRORS)
async def summary(
    user: UserDep, ctx: CtxDep, period: Literal["month", "quarter", "year"] = "month"
) -> dict:
    return out(await dash_svc.summary(ctx, user, period))


@dashboard.get("/deals", summary="Deals ranked by expiry and interest match", responses=AUTH_ERRORS)
async def deals(user: UserDep, ctx: CtxDep, limit: int = Query(10, le=50)) -> list:
    return out(await dash_svc.deals(ctx, user, limit))


@dashboard.get("/spend", summary="Spend by family member and category", responses=AUTH_ERRORS)
async def spend(
    user: UserDep, ctx: CtxDep, period: Literal["month", "quarter", "year"] = "month"
) -> dict:
    return out(await dash_svc.spend(ctx, user, period))


# ----- jobs -------------------------------------------------------------------


@jobs.get("/{job_id}", summary="Background job status", responses=AUTH_ERRORS)
async def job(job_id: str, user: UserDep) -> dict:
    from app.workers.celery_app import celery

    result = celery.AsyncResult(job_id)
    return {
        "id": job_id,
        "state": result.state,
        "result": out(result.result) if result.successful() else None,
    }


# ----- admin ------------------------------------------------------------------


@admin.get(
    "/config", response_model=AppConfig, summary="Application configuration", responses=AUTH_ERRORS
)
async def get_app_config(_: AdminDep, ctx: CtxDep) -> AppConfig:
    return await get_config(ctx.db)


@admin.put(
    "/config",
    response_model=AppConfig,
    summary="Replace application configuration",
    responses={**AUTH_ERRORS, 422: {}},
)
async def put_app_config(body: AppConfig, admin_user: AdminDep, ctx: CtxDep) -> AppConfig:
    return await save_config(ctx.db, body, admin_user.id)


@admin.get("/users", summary="All users", responses=AUTH_ERRORS)
async def users(_: AdminDep, ctx: CtxDep) -> list:
    return out(await admin_svc.list_users(ctx))


@admin.put(
    "/users/{user_id}",
    summary="Change role, disable, or reset password",
    responses={**AUTH_ERRORS, 404: {}, 422: {}},
)
async def update_user(
    user_id: str,
    admin_user: AdminDep,
    ctx: CtxDep,
    body: dict[str, Any] = Body(
        examples=[{"role": "admin"}, {"disabled": True}, {"new_password": "temp-pass-123"}]
    ),
) -> dict:
    await admin_svc.update_user(ctx, admin_user.id, user_id, body)
    return {"ok": True}


@admin.get("/outbox", summary="Recent emails and texts (all users)")
async def admin_outbox(
    _: AdminDep, ctx: CtxDep, limit: int = Query(100, le=500), kind: str | None = None
) -> list:
    from app.services import notify

    rows = await notify.outbox(ctx, None, limit, kind)
    for r in rows:
        r.pop("html", None)
    return out(rows)


@admin.get("/stats", summary="System counts", responses=AUTH_ERRORS)
async def stats(_: AdminDep, ctx: CtxDep) -> dict:
    return out(await admin_svc.stats(ctx))


@admin.post(
    "/run/{task}",
    summary="Run a background task now",
    description="dispatch_due · ingest_results · reminders · deal_feeds · reconcile",
    responses=AUTH_ERRORS,
)
async def run_task(
    task: Literal[
        "dispatch_due",
        "ingest_results",
        "reminders",
        "deal_feeds",
        "reconcile",
        "market_search",
        "deliver_alerts",
        "digests",
        "incoming_payments",
        "poll_inbox",
    ],
    _: AdminDep,
    ctx: CtxDep,
) -> dict:
    name = {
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
    }[task]
    return {"job_id": await ctx.jobs.enqueue(name)}
