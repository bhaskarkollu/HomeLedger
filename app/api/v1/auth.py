"""Auth: register, login, refresh, logout, change password."""

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, Field

from app.api.v1._common import AUTH_ERRORS, clear_auth_cookies, client_ip, set_auth_cookies
from app.core.deps import CtxDep, UserDep
from app.core.errors import DomainError, Unauthorized
from app.services import auth as auth_service
from app.services.app_config import get_config

router = APIRouter(prefix="/auth", tags=["Auth"])


class RegisterIn(BaseModel):
    username: str = Field(examples=["alex"])
    email: str = Field(examples=["alex@example.com"])
    password: str = Field(examples=["correct-horse-battery"])
    name: str = Field(examples=["Alex Morgan"])
    invite: str | None = Field(default=None, description="Invite token from a family link")


class LoginIn(BaseModel):
    login: str = Field(description="Username or email", examples=["test"])
    password: str = Field(examples=["test"])


class TokenOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"  # noqa: S105 - OAuth2 token type, not a secret
    expires_in: int
    user_id: str
    role: str
    onboarding_step: int


class RefreshIn(BaseModel):
    refresh_token: str | None = None


class PasswordIn(BaseModel):
    current_password: str
    new_password: str


class TooManyAttempts(DomainError):
    status = 429
    title = "Too many login attempts"


def _token_out(ctx, user: dict, access: str, refresh: str) -> TokenOut:
    return TokenOut(
        access_token=access,
        refresh_token=refresh,
        expires_in=ctx.settings.access_token_min * 60,
        user_id=user["user_id"],
        role=user.get("role", "user"),
        onboarding_step=user.get("onboarding_step", 1),
    )


@router.post(
    "/register",
    response_model=TokenOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create an account",
    responses={403: {"description": "Registration closed"}, 409: {}, 422: {}},
)
async def register(body: RegisterIn, response: Response, ctx: CtxDep) -> TokenOut:
    config = await get_config(ctx.db)
    user = await auth_service.register(
        ctx.db,
        ctx.settings,
        username=body.username,
        email=body.email,
        password=body.password,
        name=body.name,
        invite_token=body.invite,
        registration_open=config.flags.registration_open,
    )
    access, refresh = await auth_service.issue_tokens(ctx.db, user, ctx.settings)
    set_auth_cookies(
        response, access, refresh, ctx.settings.cookie_secure, ctx.settings.refresh_token_days
    )
    return _token_out(ctx, user, access, refresh)


@router.post(
    "/login",
    response_model=TokenOut,
    summary="Log in with username or email",
    description="Returns tokens and also sets httpOnly cookies for the web UI. "
    "Rate limited per IP.",
    responses={401: {}, 429: {}},
)
async def login(body: LoginIn, request: Request, response: Response, ctx: CtxDep) -> TokenOut:
    if not await auth_service.check_login_rate(
        ctx.redis, client_ip(request), ctx.settings.login_rate_per_min
    ):
        raise TooManyAttempts("Wait a minute and try again")
    user = await auth_service.authenticate(ctx.db, body.login, body.password)
    if not user:
        raise Unauthorized("Wrong username/email or password")
    access, refresh = await auth_service.issue_tokens(ctx.db, user, ctx.settings)
    set_auth_cookies(
        response, access, refresh, ctx.settings.cookie_secure, ctx.settings.refresh_token_days
    )
    return _token_out(ctx, user, access, refresh)


@router.post(
    "/refresh",
    response_model=TokenOut,
    summary="Rotate the refresh token",
    description="Send the refresh token in the body, or rely on the hl_refresh cookie.",
    responses={401: {}},
)
async def refresh(body: RefreshIn, request: Request, response: Response, ctx: CtxDep) -> TokenOut:
    raw = body.refresh_token or request.cookies.get("hl_refresh")
    rotated = await auth_service.rotate_refresh(ctx.db, raw, ctx.settings) if raw else None
    if not rotated:
        raise Unauthorized("Refresh token is invalid or expired")
    user, access, new_refresh = rotated
    set_auth_cookies(
        response, access, new_refresh, ctx.settings.cookie_secure, ctx.settings.refresh_token_days
    )
    return _token_out(ctx, user, access, new_refresh)


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Log out",
    description="Revokes the refresh token and clears cookies.",
)
async def logout(body: RefreshIn, request: Request, ctx: CtxDep) -> Response:
    await auth_service.logout(ctx.db, body.refresh_token or request.cookies.get("hl_refresh"))
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_auth_cookies(response)
    return response


@router.post(
    "/password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Change your password",
    responses={**AUTH_ERRORS, 422: {}},
)
async def change_password(body: PasswordIn, user: UserDep, ctx: CtxDep) -> Response:
    await auth_service.change_password(
        ctx.db, ctx.settings, user.id, body.current_password, body.new_password
    )
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_auth_cookies(response)
    return response
