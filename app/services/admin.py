"""Admin: user management and system overview."""

from typing import Any

from app.core.context import Ctx
from app.core.errors import NotFound, ValidationFailed
from app.core.security import hash_password
from app.core.util import oid, utcnow
from app.db.mongo import AUTH_TOKENS, PURCHASES, RECEIPTS, USERS
from app.services.app_config import audit


async def list_users(ctx: Ctx) -> list[dict[str, Any]]:
    users = (
        await ctx.db[USERS]
        .find({}, {"auth.password_hash": 0})
        .sort("created_at", 1)
        .to_list(length=500)
    )
    out = []
    for u in users:
        out.append(
            {
                "id": u["user_id"],
                "username": u["username"],
                "name": u.get("name"),
                "email": u["auth"]["email"],
                "role": u.get("role", "user"),
                "disabled": u.get("disabled", False),
                "family": len(u.get("family", [])),
                "onboarding_step": u.get("onboarding_step", 1),
                "created_at": u.get("created_at"),
                "last_login_at": u.get("last_login_at"),
                "must_change_password": u.get("must_change_password", False),
            }
        )
    return out


async def update_user(ctx: Ctx, actor_id: str, user_id: str, data: dict[str, Any]) -> None:
    key = oid(user_id)
    user = await ctx.db[USERS].find_one({"_id": key}) if key else None
    if not user:
        raise NotFound("User not found")
    update: dict[str, Any] = {"updated_at": utcnow()}
    if "role" in data:
        if data["role"] not in ("user", "admin"):
            raise ValidationFailed("role must be user or admin")
        if user_id == actor_id and data["role"] != "admin":
            raise ValidationFailed("You cannot remove your own admin role")
        update["role"] = data["role"]
    if "disabled" in data:
        disabled = str(data["disabled"]).lower() in ("true", "1", "on", "yes")
        if user_id == actor_id and disabled:
            raise ValidationFailed("You cannot disable yourself")
        update["disabled"] = disabled
        if disabled:
            await ctx.db[AUTH_TOKENS].delete_many({"user_id": user_id})
    if data.get("new_password"):
        if len(data["new_password"]) < ctx.settings.min_password_length:
            raise ValidationFailed(f"Password needs {ctx.settings.min_password_length}+ characters")
        update["auth.password_hash"] = hash_password(data["new_password"])
        update["auth.password_changed_at"] = utcnow()
        update["must_change_password"] = True
        await ctx.db[AUTH_TOKENS].delete_many({"user_id": user_id})
    await ctx.db[USERS].update_one({"_id": key}, {"$set": update})
    await audit(
        ctx.db,
        actor_id,
        "user.update",
        {"user_id": user_id, "fields": [k for k in update if k != "auth.password_hash"]},
    )


async def stats(ctx: Ctx) -> dict[str, Any]:
    pg = await ctx.pg.one(
        """SELECT (SELECT COUNT(*) FROM spend_ledger) AS ledger_lines,
                  (SELECT COUNT(*) FROM tracked_items WHERE active) AS tracked_active,
                  (SELECT COUNT(*) FROM price_observations) AS price_points,
                  (SELECT COUNT(*) FROM alerts WHERE status='open') AS open_alerts,
                  (SELECT COUNT(*) FROM card_transactions) AS card_txns"""
    )
    return {
        "users": await ctx.db[USERS].count_documents({}),
        "purchases": await ctx.db[PURCHASES].count_documents({}),
        "receipts": await ctx.db[RECEIPTS].count_documents({}),
        **(pg or {}),
    }
