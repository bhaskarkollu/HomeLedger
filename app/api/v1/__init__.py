"""Version 1 API."""

from fastapi import APIRouter

from app.api.v1 import auth, health, incoming, meta, notifications, plans, purchases, users

api_router = APIRouter(prefix="/api/v1")
for r in (
    health.router,
    meta.router,
    auth.router,
    users.router,
    users.family,
    purchases.router,
    purchases.receipts,
    purchases.statements,
    plans.events,
    plans.policies,
    plans.watch,
    plans.alerts,
    plans.dashboard,
    plans.jobs,
    plans.admin,
    incoming.router,
    incoming.inbound,
    notifications.router,
    notifications.returns,
):
    api_router.include_router(r)
