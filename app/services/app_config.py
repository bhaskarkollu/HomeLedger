"""Admin-editable application configuration, stored as one Mongo document (`app_config/global`)."""

from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field, HttpUrl

from app.core.util import utcnow
from app.db.mongo import APP_CONFIG, AUDIT_LOG

CONFIG_ID = "global"

CATEGORIES = [
    "food",
    "groceries",
    "travel",
    "electronics",
    "apparel",
    "household",
    "utilities",
    "subscriptions",
    "entertainment",
    "other",
]


class CrawlConfig(BaseModel):
    return_interval_h: int = Field(6, ge=1, le=48)
    return_final_days: int = Field(3, ge=1, le=14)
    return_final_interval_h: int = Field(2, ge=1, le=24)
    watch_interval_h: int = Field(12, ge=1, le=168)
    deal_interval_h: int = Field(24, ge=1, le=168)
    max_consecutive_failures: int = Field(5, ge=1, le=50)


class PriceDropConfig(BaseModel):
    min_abs: float = Field(2.0, ge=0)
    min_pct: float = Field(3.0, ge=0, le=100)


class ReminderConfig(BaseModel):
    # Days before the last return day; 0 = the last day itself
    return_days: list[int] = [7, 2, 1, 0]
    renewal_days: list[int] = [30, 7]
    event_days: list[int] = [14, 3]


class FeatureFlags(BaseModel):
    registration_open: bool = True
    email_alerts: bool = True
    sms_alerts: bool = True
    price_tracking: bool = True
    market_search: bool = True


class NotificationConfig(BaseModel):
    """When digests and payment checks go out (household time zone, APP_TIMEZONE)."""

    digest_hour: int = Field(8, ge=0, le=23)
    weekly_day: str = Field("mon", pattern="^(mon|tue|wed|thu|fri|sat|sun)$")
    payment_prompt_hour: int = Field(9, ge=0, le=23)
    payment_followup_days: int = Field(7, ge=1, le=30)
    active_user_days: int = Field(60, ge=1, le=3650)
    sms_kinds: list[str] = ["return_due_last", "price_match", "payment_check", "payment_overdue"]


class MarketSource(BaseModel):
    """A place the sandbox may search for the same or similar products.

    `search_url` must contain {q}; the page is read for structured product data only
    (JSON-LD / microdata). `api` names a retailer API whose key you put in
    secrets/retailer_keys.json (e.g. "bestbuy")."""

    name: str = Field(min_length=1, max_length=60)
    search_url: str | None = Field(default=None, max_length=300)
    api: str | None = Field(default=None, max_length=30)
    enabled: bool = True


class MarketConfig(BaseModel):
    interval_h: int = Field(24, ge=1, le=168)
    final_days_interval_h: int = Field(8, ge=1, le=48)
    similar_threshold: float = Field(0.55, ge=0.2, le=0.95)
    similar_min_saving_pct: float = Field(10.0, ge=0, le=90)
    max_results_per_source: int = Field(8, ge=1, le=30)
    sources: list[MarketSource] = [
        MarketSource(name="Best Buy API", api="bestbuy"),
    ]


CONFIG_VERSION = 2


class AppConfig(BaseModel):
    version: int = CONFIG_VERSION
    return_policy_default_days: int = Field(30, ge=0, le=365)
    return_policies: dict[str, int] = {
        "target": 90,
        "walmart": 90,
        "costco": 90,
        "best buy": 15,
        "amazon": 30,
        "apple": 14,
    }
    merchant_categories: dict[str, str] = {
        "uber eats": "food",
        "doordash": "food",
        "restaurant": "food",
        "cafe": "food",
        "pizza": "food",
        "starbucks": "food",
        "olive garden": "food",
        "kroger": "groceries",
        "whole foods": "groceries",
        "trader joe": "groceries",
        "safeway": "groceries",
        "delta": "travel",
        "united": "travel",
        "american airlines": "travel",
        "southwest": "travel",
        "marriott": "travel",
        "hilton": "travel",
        "airbnb": "travel",
        "uber": "travel",
        "lyft": "travel",
        "shell": "travel",
        "best buy": "electronics",
        "apple": "electronics",
        "newegg": "electronics",
        "old navy": "apparel",
        "nike": "apparel",
        "gap": "apparel",
        "costco": "household",
        "target": "household",
        "walmart": "household",
        "home depot": "household",
        "netflix": "subscriptions",
        "spotify": "subscriptions",
        "comcast": "utilities",
        "verizon": "utilities",
        "at&t": "utilities",
    }
    crawl: CrawlConfig = CrawlConfig()
    price_drop: PriceDropConfig = PriceDropConfig()
    reminders: ReminderConfig = ReminderConfig()
    deal_feeds: list[HttpUrl] = []
    flags: FeatureFlags = FeatureFlags()
    notifications: NotificationConfig = NotificationConfig()
    market: MarketConfig = MarketConfig()

    def return_days_for(self, store: str) -> int:
        name = (store or "").lower()
        for key, days in self.return_policies.items():
            if key in name:
                return days
        return self.return_policy_default_days

    def category_for(self, merchant: str, fallback: str = "other") -> str:
        name = (merchant or "").lower()
        for key, category in self.merchant_categories.items():
            if key in name:
                return category
        return fallback


async def get_config(db: AsyncIOMotorDatabase) -> AppConfig:
    doc = await db[APP_CONFIG].find_one({"_id": CONFIG_ID})
    if not doc:
        return AppConfig()
    doc.pop("_id", None)
    for key in ("created_at", "updated_at", "updated_by"):
        doc.pop(key, None)
    return AppConfig.model_validate(upgrade(doc))


def upgrade(doc: dict[str, Any]) -> dict[str, Any]:
    """Bring a stored config written by an older release up to CONFIG_VERSION.

    Only values that still equal the old defaults are changed; admin edits are kept."""
    version = int(doc.get("version") or 1)
    if version < 2:
        reminders = doc.setdefault("reminders", {})
        if reminders.get("return_days") in (None, [7, 3, 1]):
            reminders["return_days"] = [7, 2, 1, 0]
        flags = doc.setdefault("flags", {})
        if flags.get("email_alerts") is False:
            flags["email_alerts"] = True
    doc["version"] = CONFIG_VERSION
    return doc


async def save_config(db: AsyncIOMotorDatabase, config: AppConfig, actor_id: str) -> AppConfig:
    now = utcnow()
    data: dict[str, Any] = config.model_dump(mode="json")
    await db[APP_CONFIG].update_one(
        {"_id": CONFIG_ID},
        {
            "$set": {**data, "updated_at": now, "updated_by": actor_id},
            "$setOnInsert": {"created_at": now},
        },
        upsert=True,
    )
    await audit(db, actor_id, "config.update", {"keys": sorted(data)})
    return config


async def ensure_config(db: AsyncIOMotorDatabase) -> None:
    existing = await db[APP_CONFIG].find_one({"_id": CONFIG_ID})
    if existing and int(existing.get("version") or 1) < CONFIG_VERSION:
        upgraded = await get_config(db)
        await db[APP_CONFIG].update_one(
            {"_id": CONFIG_ID},
            {"$set": {**upgraded.model_dump(mode="json"), "updated_at": utcnow()}},
        )
        await audit(db, "system", "config.upgrade", {"to": CONFIG_VERSION})
    if not existing:
        now = utcnow()
        await db[APP_CONFIG].insert_one(
            {
                "_id": CONFIG_ID,
                **AppConfig().model_dump(mode="json"),
                "created_at": now,
                "updated_at": now,
                "updated_by": "system",
            }
        )


async def audit(db: AsyncIOMotorDatabase, actor_id: str, action: str, detail: dict) -> None:
    await db[AUDIT_LOG].insert_one(
        {"at": utcnow(), "actor_id": actor_id, "action": action, "detail": detail}
    )
