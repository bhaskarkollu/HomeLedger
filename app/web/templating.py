"""Jinja2 environment, filters and form helpers for server-rendered pages."""

import re
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.templating import Jinja2Templates
from starlette.datastructures import FormData

from app import __version__
from app.core.errors import Forbidden
from app.core.util import as_date, is_calendar_date, to_local, today, tz_name

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
env = templates.env
env.globals["app_version"] = __version__
env.globals["today"] = today
env.globals["tz_name"] = tz_name


@lru_cache(maxsize=1)
def timezones() -> list[str]:
    """IANA zones people pick from (Area/City), e.g. America/Chicago, Asia/Kolkata."""
    from zoneinfo import available_timezones

    areas = ("Africa/", "America/", "Asia/", "Atlantic/", "Australia/", "Europe/", "Indian/",
             "Pacific/")  # fmt: skip
    return sorted(z for z in available_timezones() if z.startswith(areas)) + ["UTC"]


env.globals["timezones"] = timezones

NAV = [
    {"href": "/", "label": "Dashboard", "key": "dashboard"},
    {"href": "/purchases", "label": "Purchases", "key": "purchases"},
    {"href": "/spend", "label": "Spend", "key": "spend"},
    {"href": "/plans", "label": "Plans & policies", "key": "plans"},
    {"href": "/watchlist", "label": "Watchlist", "key": "watchlist"},
    {"href": "/payments", "label": "Incoming payments", "key": "payments"},
    {"href": "/family", "label": "Family", "key": "family"},
]


def f_money(value: Any, blank: str = "—") -> str:
    if value is None or value == "":
        return blank
    try:
        d = Decimal(str(value))
    except Exception:  # noqa: BLE001
        return str(value)
    sign = "-" if d < 0 else ""
    return f"{sign}${abs(d):,.2f}"


def f_date(value: Any, fmt: str = "%b %-d, %Y") -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, str):
        value = as_date(value) or value
    if isinstance(value, datetime) and not is_calendar_date(value):
        value = to_local(value)  # stored UTC -> the viewer's time zone
    if isinstance(value, datetime | date):
        return value.strftime(fmt)
    return str(value)


def f_when(value: Any, fmt: str = "%b %-d, %Y %-I:%M %p") -> str:
    """A UTC timestamp in the viewer's time zone, with the zone's abbreviation."""
    if not isinstance(value, datetime):
        return f_date(value, fmt)
    local = to_local(value)
    return f"{local.strftime(fmt)} {local.tzname()}"


def f_short(value: Any) -> str:
    return f_date(value, "%b %-d")


def f_days(value: Any) -> str:
    d = as_date(value)
    if d is None:
        return ""
    n = (d - today()).days
    if n == 0:
        return "today"
    if n == 1:
        return "tomorrow"
    if n < 0:
        return f"{-n} d ago"
    return f"{n} d"


def f_label(value: Any) -> str:
    return str(value or "").replace("_", " ").capitalize()


def f_join(value: Any) -> str:
    return ", ".join(value) if isinstance(value, list) else (value or "")


def f_host(value: Any) -> str:
    host = urlsplit(str(value or "")).hostname or ""
    return host.removeprefix("www.")


env.filters.update(
    money=f_money,
    date=f_date,
    when=f_when,
    short=f_short,
    days=f_days,
    label=f_label,
    joinlist=f_join,
    host=f_host,
)


def render(request: Request, name: str, ctx: dict[str, Any] | None = None, status: int = 200):
    data = {
        "nav": NAV,
        "user": getattr(request.state, "user", None),
        "ok": request.query_params.get("ok"),
        "err": request.query_params.get("err"),
    }
    data.update(ctx or {})
    return templates.TemplateResponse(request, name, data, status_code=status)


def check_origin(request: Request) -> None:
    """Reject cross-site form posts (defence in depth on top of SameSite=Lax cookies)."""
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        return
    if urlsplit(origin).netloc != request.url.netloc:
        raise Forbidden("Cross-site form submission blocked")


async def form_dict(request: Request) -> dict[str, Any]:
    check_origin(request)
    form = await request.form()
    return form_to_dict(form)


def form_to_dict(form: FormData) -> dict[str, Any]:
    """Flatten a form; `items-0-name` style fields become lists of dicts; repeated keys lists."""
    data: dict[str, Any] = {}
    rows: dict[str, dict[int, dict[str, Any]]] = {}
    pattern = re.compile(r"^(?P<group>[a-z_]+)-(?P<idx>\d+)-(?P<field>[a-z_0-9]+)$")
    for key in form:
        values = form.getlist(key)
        m = pattern.match(key)
        if m:
            rows.setdefault(m["group"], {}).setdefault(int(m["idx"]), {})[m["field"]] = values[-1]
        elif len(values) > 1:
            data[key] = [v for v in values if isinstance(v, str)]
        else:
            data[key] = values[0]
    for group, by_idx in rows.items():
        data[group] = [
            by_idx[i] for i in sorted(by_idx) if any(str(v).strip() for v in by_idx[i].values())
        ]
    return data
