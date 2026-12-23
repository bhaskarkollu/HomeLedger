"""Login, registration, logout, password change and onboarding pages."""

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from app.api.v1._common import clear_auth_cookies, client_ip, set_auth_cookies
from app.core.deps import OptionalWebUserDep, WebUserDep
from app.core.errors import DomainError
from app.core.util import valid_timezone
from app.db.mongo import USERS
from app.services import auth as auth_service
from app.services import users as users_service
from app.services.app_config import get_config
from app.services.users import HOBBIES, ONBOARDING_STEPS, RELATIONSHIPS, VACATION_STYLES
from app.web.templating import form_dict, render

router = APIRouter(include_in_schema=False)


def _safe_next(value: str | None) -> str:
    return value if value and value.startswith("/") and not value.startswith("//") else "/"


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


@router.get("/login")
async def login_page(request: Request, user: OptionalWebUserDep):
    if user:
        return _redirect("/")
    ctx = request.app.state.ctx
    show_demo = ctx.settings.environment != "prod" and ctx.settings.seed_test_user
    return render(
        request,
        "auth/login.html",
        {"next": request.query_params.get("next", "/"), "show_demo": show_demo},
    )


@router.post("/login")
async def login_submit(request: Request):
    ctx = request.app.state.ctx
    form = await form_dict(request)
    nxt = _safe_next(form.get("next"))
    if not await auth_service.check_login_rate(
        ctx.redis, client_ip(request), ctx.settings.login_rate_per_min
    ):
        return render(
            request,
            "auth/login.html",
            {"error": "Too many attempts. Wait a minute.", "next": nxt, "login": form.get("login")},
            429,
        )
    user = await auth_service.authenticate(ctx.db, form.get("login", ""), form.get("password", ""))
    if not user:
        return render(
            request,
            "auth/login.html",
            {
                "error": "Wrong username/email or password.",
                "next": nxt,
                "login": form.get("login"),
                "show_demo": ctx.settings.environment != "prod" and ctx.settings.seed_test_user,
            },
            401,
        )
    access, refresh = await auth_service.issue_tokens(ctx.db, user, ctx.settings)
    target = nxt
    if user.get("must_change_password"):
        target = "/profile/password?ok=Please+set+a+new+password"
    elif user.get("onboarding_step", 1) < users_service.DONE and user.get("role") != "admin":
        target = f"/onboarding/{user.get('onboarding_step', 1)}"
    response = _redirect(target)
    set_auth_cookies(
        response, access, refresh, ctx.settings.cookie_secure, ctx.settings.refresh_token_days
    )
    return response


@router.get("/register")
async def register_page(request: Request):
    ctx = request.app.state.ctx
    config = await get_config(ctx.db)
    invite = request.query_params.get("invite")
    return render(
        request,
        "auth/register.html",
        {"invite": invite, "closed": not config.flags.registration_open and not invite},
    )


@router.post("/register")
async def register_submit(request: Request):
    ctx = request.app.state.ctx
    form = await form_dict(request)
    config = await get_config(ctx.db)
    try:
        if form.get("password") != form.get("password2"):
            raise DomainError("Passwords do not match")
        user = await auth_service.register(
            ctx.db,
            ctx.settings,
            username=form.get("username", ""),
            email=form.get("email", ""),
            password=form.get("password", ""),
            name=form.get("name", ""),
            invite_token=form.get("invite") or None,
            registration_open=config.flags.registration_open,
        )
    except DomainError as exc:
        return render(
            request,
            "auth/register.html",
            {
                "error": exc.detail or exc.title,
                "errors": exc.errors,
                "form": form,
                "invite": form.get("invite"),
            },
            422,
        )
    # The browser reports its time zone; the user can change it in onboarding/profile
    if tz := valid_timezone(form.get("timezone")):
        await ctx.db[USERS].update_one({"user_id": user["user_id"]}, {"$set": {"timezone": tz}})
        user["timezone"] = tz
    access, refresh = await auth_service.issue_tokens(ctx.db, user, ctx.settings)
    response = _redirect("/onboarding/1")
    set_auth_cookies(
        response, access, refresh, ctx.settings.cookie_secure, ctx.settings.refresh_token_days
    )
    return response


@router.post("/logout")
async def logout(request: Request):
    await form_dict(request)
    await auth_service.logout(request.app.state.ctx.db, request.cookies.get("hl_refresh"))
    response = _redirect("/login?ok=Logged+out")
    clear_auth_cookies(response)
    return response


@router.get("/profile/password")
async def password_page(request: Request, user: WebUserDep):
    return render(request, "auth/password.html", {"active": "profile"})


@router.post("/profile/password")
async def password_submit(request: Request, user: WebUserDep):
    ctx = request.app.state.ctx
    form = await form_dict(request)
    try:
        if form.get("new_password") != form.get("new_password2"):
            raise DomainError("New passwords do not match")
        await auth_service.change_password(
            ctx.db,
            ctx.settings,
            user.id,
            form.get("current_password", ""),
            form.get("new_password", ""),
        )
    except DomainError as exc:
        return render(request, "auth/password.html", {"error": exc.detail or exc.title}, 422)
    response = _redirect("/login?ok=Password+changed.+Log+in+again")
    clear_auth_cookies(response)
    return response


# ----- onboarding -------------------------------------------------------------


@router.get("/onboarding")
async def onboarding_root(user: WebUserDep):
    return _redirect(f"/onboarding/{min(user.onboarding_step, 5)}")


@router.get("/onboarding/{step}")
async def onboarding_page(request: Request, step: int, user: WebUserDep):
    if step not in ONBOARDING_STEPS:
        return _redirect("/onboarding/1")
    return render(
        request,
        "onboarding.html",
        {
            "step": step,
            "steps": ONBOARDING_STEPS,
            "doc": user.doc,
            "hobbies": HOBBIES,
            "relationships": RELATIONSHIPS,
            "vacation_styles": VACATION_STYLES,
        },
    )


@router.post("/onboarding/{step}")
async def onboarding_submit(request: Request, step: int, user: WebUserDep):
    ctx = request.app.state.ctx
    form = await form_dict(request)
    try:
        await users_service.save_step(ctx.db, user.id, step, form)
    except DomainError as exc:
        return render(
            request,
            "onboarding.html",
            {
                "step": step,
                "steps": ONBOARDING_STEPS,
                "doc": {**user.doc, **form},
                "hobbies": HOBBIES,
                "relationships": RELATIONSHIPS,
                "vacation_styles": VACATION_STYLES,
                "error": exc.detail,
            },
            422,
        )
    if form.get("action") == "back" and step > 1:
        return _redirect(f"/onboarding/{step - 1}")
    if step >= 5:
        return _redirect("/?ok=Setup+complete")
    return _redirect(f"/onboarding/{step + 1}")
