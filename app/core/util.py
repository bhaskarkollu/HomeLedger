"""Small shared helpers: time, money, Mongo encoding."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bson import Decimal128, ObjectId

CENT = Decimal("0.01")


def utcnow() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------- time and time zones
#
# Storage rule: every timestamp is stored in UTC (utcnow(); Mongo and Postgres both keep
# UTC). Calendar dates that have no time of day (purchase date, return-by, due dates,
# birthdays) are stored as plain dates. "Today", "now" and everything shown on screen or
# in a message use the time zone of the user being served, chosen in their profile
# (`users.timezone`), falling back to the household default APP_TIMEZONE.

_USER_TZ: ContextVar[str | None] = ContextVar("hl_user_tz", default=None)


def valid_timezone(name: str | None) -> str | None:
    """The IANA name if it's a real time zone ("America/Chicago"), else None."""
    if not name or not isinstance(name, str):
        return None
    try:
        ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None
    return name.strip()


def default_timezone() -> str:
    from app.core.config import get_settings

    return valid_timezone(get_settings().app_timezone) or "UTC"


def user_timezone(user_doc: dict | None) -> str:
    """The time zone a user picked in their profile, or the household default."""
    return valid_timezone((user_doc or {}).get("timezone")) or default_timezone()


def tz_name() -> str:
    return _USER_TZ.get() or default_timezone()


def local_tz() -> ZoneInfo:
    """Time zone of the user being served (request or job), else APP_TIMEZONE."""
    return ZoneInfo(tz_name())


def set_timezone(name: str | None) -> None:
    """Use this time zone for the rest of the current request."""
    _USER_TZ.set(valid_timezone(name))


@contextmanager
def use_timezone(name: str | None) -> Iterator[None]:
    """Work in one user's time zone (background jobs looping over users)."""
    token = _USER_TZ.set(valid_timezone(name))
    try:
        yield
    finally:
        _USER_TZ.reset(token)


def local_now() -> datetime:
    return datetime.now(local_tz())


def today() -> date:
    """Today's date where the current user is (return windows, due dates)."""
    return local_now().date()


def earliest_today() -> date:
    """The calendar date in the earliest time zone (UTC-12). Shared jobs use it so an
    item is never dropped while it is still 'today' for somebody."""
    return (utcnow() - timedelta(hours=12)).date()


def to_local(value: datetime) -> datetime:
    """A stored UTC timestamp shown in the current user's time zone."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(local_tz())


def local_day_start_utc(d: date) -> datetime:
    """Midnight of a local calendar day, as the UTC instant to store or query with."""
    return datetime.combine(d, time.min, tzinfo=local_tz()).astimezone(UTC)


def is_calendar_date(value: datetime) -> bool:
    """Mongo keeps plain dates as midnight UTC; those are dates, not instants."""
    v = value if value.tzinfo is None else value.astimezone(UTC)
    return v.hour == v.minute == v.second == v.microsecond == 0


def money(value: Any, default: Decimal | None = Decimal("0.00")) -> Decimal | None:
    """Parse '$1,234.50', '-20.00', Decimal128, float or int into a 2-dp Decimal."""
    if value is None or value == "":
        return default
    if isinstance(value, Decimal128):
        value = value.to_decimal()
    if isinstance(value, str):
        cleaned = value.replace("$", "").replace(",", "").strip()
        negative = cleaned.startswith("(") and cleaned.endswith(")")
        cleaned = cleaned.strip("()")
        try:
            result = Decimal(cleaned)
        except InvalidOperation:
            return default
        result = -result if negative else result
    else:
        result = Decimal(str(value))
    return result.quantize(CENT, rounding=ROUND_HALF_UP)


def to_mongo(value: Any) -> Any:
    """Recursively convert Decimal -> Decimal128 and date -> datetime for BSON."""
    if isinstance(value, Decimal):
        return Decimal128(value)
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=UTC)
    if isinstance(value, dict):
        return {k: to_mongo(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [to_mongo(v) for v in value]
    return value


def from_mongo(value: Any) -> Any:
    """Recursively convert Decimal128 -> Decimal and ObjectId -> str."""
    if isinstance(value, Decimal128):
        return value.to_decimal()
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, dict):
        return {k: from_mongo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_mongo(v) for v in value]
    return value


def oid(value: str) -> ObjectId | None:
    return ObjectId(value) if ObjectId.is_valid(value) else None


def as_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def split_csv(value: str | list[str] | None) -> list[str]:
    if not value:
        return []
    items = value if isinstance(value, list) else str(value).split(",")
    return [i.strip() for i in items if i and i.strip()]
