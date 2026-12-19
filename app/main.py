"""Application factory.

Run: uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

import structlog
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from app import __version__
from app.api.v1 import api_router
from app.api.v1._common import set_auth_cookies
from app.core.config import Settings, get_settings
from app.core.context import Ctx, build_ctx, close_ctx
from app.core.deps import LoginRequired
from app.core.errors import register_error_handlers
from app.core.logging import RequestIdMiddleware, configure_logging
from app.db.indexes import ensure_mongo_indexes
from app.web.routes import router as web_router

WEB_DIR = Path(__file__).parent / "web"

OPENAPI_TAGS = [
    {
        "name": "Auth",
        "description": "Register, log in (username or email), refresh, log out. "
        "Tokens are returned in the body and also set as httpOnly cookies.",
    },
    {"name": "Users", "description": "Profile and the 5-step onboarding."},
    {"name": "Family", "description": "Family members and register-as-user invites."},
    {"name": "Purchases", "description": "Purchase history and return windows."},
    {"name": "Receipts", "description": "Receipt upload or link, OCR status, confirm."},
    {"name": "Statements", "description": "Card statement import and spend by card."},
    {
        "name": "Events",
        "description": "Birthdays, anniversaries, get-togethers and their purchase lists.",
    },
    {
        "name": "Policies",
        "description": "Insurance (personal, home, auto, rental, travel) and subscriptions.",
    },
    {"name": "Watchlist", "description": "Watched items, price history and buy advice."},
    {"name": "Alerts", "description": "Price drops, return, renewal and event reminders."},
    {"name": "Dashboard", "description": "Deals, plans and spend summaries."},
    {"name": "Admin", "description": "Application configuration and user management (admin role)."},
    {"name": "Meta", "description": "Health, job status and the route catalogue."},
]


class AuthCookieMiddleware(BaseHTTPMiddleware):
    """Write rotated tokens (from a silent refresh in get_current_user) onto the response."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        cookies = getattr(request.state, "auth_cookies", None)
        if cookies:
            s = request.app.state.ctx.settings
            set_auth_cookies(
                response, cookies[0], cookies[1], s.cookie_secure, s.refresh_token_days
            )
        return response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response


def create_app(
    settings: Settings | None = None, ctx_factory: Callable[[Settings], Ctx] | None = None
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_json)
    log = structlog.get_logger("app")
    if settings.environment == "prod" and settings.secret_key.get_secret_value() in (
        "change-me",
        "change-me-in-env",
    ):
        raise RuntimeError("Set SECRET_KEY in .env before running in prod")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        ctx = ctx_factory(settings) if ctx_factory else build_ctx(settings)
        attach_ctx(app, ctx)
        if settings.environment != "test":
            try:
                await asyncio.wait_for(ensure_mongo_indexes(ctx.db), timeout=10)
            except Exception as exc:  # noqa: BLE001 - startup must not fail on this
                log.warning("mongo_indexes_skipped", error=type(exc).__name__)
        log.info("startup", version=__version__, environment=settings.environment)
        yield
        await close_ctx(ctx)
        log.info("shutdown")

    app = FastAPI(
        title="HomeLedger API",
        version=__version__,
        summary="Household purchases, returns, renewals and deals.",
        description="Self-hosted household marketplace tracker. All endpoints live under "
        "`/api/v1`. Authenticate with `POST /api/v1/auth/login` (try `test` / `test`), then "
        "click **Authorize** and paste the `access_token`. A flat route list is at "
        "`/api/v1/meta/routes`.",
        openapi_tags=OPENAPI_TAGS,
        lifespan=lifespan,
        swagger_ui_parameters={"persistAuthorization": True},
    )
    app.add_middleware(AuthCookieMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestIdMiddleware)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    register_error_handlers(app)

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired) -> Response:
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        if request.headers.get("HX-Request"):
            return Response(status_code=204, headers={"HX-Redirect": "/login"})
        return RedirectResponse(f"/login?next={quote(target)}", status_code=303)

    app.include_router(api_router)
    app.include_router(web_router)
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
    _add_bearer_security(app)
    return app


def attach_ctx(app: FastAPI, ctx: Ctx) -> None:
    app.state.ctx = ctx
    app.state.settings = ctx.settings
    app.state.mongo = ctx.mongo
    app.state.postgres = ctx.postgres
    app.state.redis = ctx.redis
    app.state.files = ctx.files


def _add_bearer_security(app: FastAPI) -> None:
    """Add a Bearer scheme so Swagger's Authorize button works for every protected route."""
    original = app.openapi

    def openapi() -> dict:
        if app.openapi_schema:
            return app.openapi_schema
        schema = original()
        schema.setdefault("components", {}).setdefault("securitySchemes", {})["bearer"] = {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT",
        }
        public = {
            "/api/v1/auth/login",
            "/api/v1/auth/register",
            "/api/v1/auth/refresh",
            "/api/v1/health",
            "/api/v1/health/live",
            "/api/v1/meta/routes",
        }
        for path, ops in schema.get("paths", {}).items():
            if path in public:
                continue
            for op in ops.values():
                if isinstance(op, dict):
                    op.setdefault("security", [{"bearer": []}])
        app.openapi_schema = schema
        return schema

    app.openapi = openapi  # type: ignore[method-assign]
