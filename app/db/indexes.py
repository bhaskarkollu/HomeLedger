"""MongoDB index bootstrap. Idempotent: safe to run at every startup and from `make migrate`.

Run standalone:  python -m app.db.indexes
"""

import asyncio

import structlog
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ASCENDING, DESCENDING, TEXT, IndexModel

from app.core.config import get_settings
from app.db.mongo import Mongo

INDEXES: dict[str, list[IndexModel]] = {
    "users": [
        IndexModel([("auth.email", ASCENDING)], unique=True, name="uniq_email"),
        IndexModel([("username", ASCENDING)], unique=True, name="uniq_username"),
        IndexModel([("user_id", ASCENDING)], unique=True, sparse=True, name="uniq_user_id"),
        IndexModel([("family.linked_user_id", ASCENDING)], sparse=True, name="family_linked"),
        IndexModel([("last_login_at", DESCENDING)], name="last_login"),
        IndexModel([("phone_e164", ASCENDING)], sparse=True, name="phone_e164"),
    ],
    "notifications": [
        IndexModel(
            [("user_id", ASCENDING), ("channel", ASCENDING), ("dedupe_key", ASCENDING)],
            unique=True,
            name="uniq_user_channel_key",
        ),
        IndexModel([("user_id", ASCENDING), ("created_at", DESCENDING)], name="user_created"),
        IndexModel([("status", ASCENDING), ("created_at", ASCENDING)], name="status_created"),
        IndexModel([("ref.reply_code", ASCENDING)], sparse=True, name="reply_code"),
    ],
    "purchasehistory": [
        IndexModel([("user_id", ASCENDING), ("purchased_at", DESCENDING)], name="user_date"),
        IndexModel([("user_id", ASCENDING), ("owner_member_id", ASCENDING)], name="user_member"),
        IndexModel(
            [("user_id", ASCENDING), ("return_by", ASCENDING), ("kept", ASCENDING)],
            name="user_returns",
        ),
        IndexModel([("items.sku", ASCENDING)], sparse=True, name="item_sku"),
        IndexModel([("receipt_id", ASCENDING)], sparse=True, name="receipt"),
    ],
    "receipts": [
        IndexModel(
            [("user_id", ASCENDING), ("status", ASCENDING), ("created_at", DESCENDING)],
            name="user_status_date",
        ),
    ],
    "deals": [
        IndexModel([("expires_at", ASCENDING)], expireAfterSeconds=0, name="ttl_expires"),
        IndexModel([("title", TEXT), ("tags", TEXT)], name="text_title_tags"),
        IndexModel([("url", ASCENDING)], unique=True, name="uniq_url"),
    ],
    "auth_tokens": [
        IndexModel([("token_hash", ASCENDING)], unique=True, name="uniq_token"),
        IndexModel([("expires_at", ASCENDING)], expireAfterSeconds=0, name="ttl_expires"),
    ],
    "audit_log": [
        IndexModel([("at", DESCENDING)], name="at_desc"),
        IndexModel([("actor_id", ASCENDING), ("at", DESCENDING)], name="actor_at"),
    ],
    "invites": [
        IndexModel([("token_hash", ASCENDING)], unique=True, name="uniq_token"),
        IndexModel([("expires_at", ASCENDING)], expireAfterSeconds=0, name="ttl_expires"),
    ],
}


async def ensure_mongo_indexes(db: AsyncIOMotorDatabase) -> dict[str, list[str]]:
    created: dict[str, list[str]] = {}
    for collection, models in INDEXES.items():
        created[collection] = await db[collection].create_indexes(models)
    return created


async def _main() -> None:
    mongo = Mongo(get_settings())
    try:
        result = await ensure_mongo_indexes(mongo.db)
        structlog.get_logger("indexes").info("mongo_indexes_ready", indexes=result)
    finally:
        mongo.close()


if __name__ == "__main__":
    asyncio.run(_main())
