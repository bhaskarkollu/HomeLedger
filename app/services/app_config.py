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
    return_days: list[int] = [7, 3, 1]
    renewal_days: list[int] = [30, 7]
    event_days: list[int] = [14, 3]


class FeatureFlags(BaseModel):
    registration_open: bool = True
    email_alerts: bool = False
    price_tracking: bool = True


class AppConfig(BaseModel):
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
    return AppConfig.model_validate(doc)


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
    if not await db[APP_CONFIG].find_one({"_id": CONFIG_ID}):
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
