"""MongoDB client lifecycle (Motor, async) and collection names."""

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase

from app.core.config import Settings

# Collection names (single source of truth)
USERS = "users"
AUTH_TOKENS = "auth_tokens"
INVITES = "invites"
PURCHASES = "purchasehistory"
RECEIPTS = "receipts"
DEALS = "deals"
APP_CONFIG = "app_config"
AUDIT_LOG = "audit_log"
NOTIFICATIONS = "notifications"  # email/SMS outbox, one doc per message


class Mongo:
    """Holds one Motor client per process. Connections are opened lazily on first use."""

    def __init__(self, settings: Settings, client: AsyncIOMotorClient | None = None) -> None:
        self.client = client or AsyncIOMotorClient(
            settings.mongo_uri,
            serverSelectionTimeoutMS=int(settings.health_timeout_s * 1000),
            uuidRepresentation="standard",
            tz_aware=True,
        )
        self.db: AsyncIOMotorDatabase = self.client[settings.mongo_db]

    async def ping(self) -> None:
        await self.client.admin.command("ping")

    def close(self) -> None:
        self.client.close()
