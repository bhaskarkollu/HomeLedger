"""Small shared helpers: time, money, Mongo encoding."""

from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from bson import Decimal128, ObjectId

CENT = Decimal("0.01")


def utcnow() -> datetime:
    return datetime.now(UTC)


def today() -> date:
    return utcnow().date()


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
