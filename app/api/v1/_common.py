"""Helpers shared by API routers."""

from typing import Any

from fastapi import Request, Response

from app.workers.runner import jsonable

PROBLEM = {"description": "Problem details (RFC 7807)"}
AUTH_ERRORS: dict[int | str, dict[str, Any]] = {401: PROBLEM, 403: PROBLEM}
CRUD_ERRORS: dict[int | str, dict[str, Any]] = {401: PROBLEM, 404: PROBLEM, 422: PROBLEM}


def out(value: Any) -> Any:
    """Money as strings, dates as ISO strings, ids as strings."""
    return jsonable(value)


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    return forwarded.split(",")[0].strip() or (request.client.host if request.client else "?")


def set_auth_cookies(
    response: Response, access: str, refresh: str, secure: bool, refresh_days: int
) -> None:
    response.set_cookie(
        "hl_access", access, httponly=True, secure=secure, samesite="lax", max_age=60 * 60, path="/"
    )
    response.set_cookie(
        "hl_refresh",
        refresh,
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=refresh_days * 86400,
        path="/",
    )


def clear_auth_cookies(response: Response) -> None:
    response.delete_cookie("hl_access", path="/")
    response.delete_cookie("hl_refresh", path="/")
