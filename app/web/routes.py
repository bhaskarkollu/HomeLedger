"""Server-rendered pages (Jinja2 + HTMX). Page routes call services, never databases."""

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse

from app.api.v1.health import ready
from app.core.deps import MongoDep, PostgresDep, RedisDep, SettingsDep, WebUserDep
from app.services import alerts as alerts_svc
from app.web import pages_auth, pages_incoming, pages_money, pages_plans
from app.web.templating import render

router = APIRouter(include_in_schema=False)
router.include_router(pages_auth.router)
router.include_router(pages_money.router)
router.include_router(pages_plans.router)
router.include_router(pages_incoming.router)


@router.get("/ui/partials/status", response_class=HTMLResponse)
async def status_partial(
    request: Request, settings: SettingsDep, mongo: MongoDep, postgres: PostgresDep, redis: RedisDep
) -> HTMLResponse:
    result = await ready(Response(), settings, mongo, postgres, redis)
    return render(request, "partials/status.html", {"health": result})


@router.get("/ui/partials/alert-count", response_class=HTMLResponse)
async def alert_count(request: Request, user: WebUserDep) -> HTMLResponse:
    n = await alerts_svc.count_open(request.app.state.ctx, user.id)
    return HTMLResponse(f'<span class="badge">{n}</span>' if n else "")
