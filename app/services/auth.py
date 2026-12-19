"""Accounts, login, refresh-token rotation and logout."""

import re
from datetime import timedelta
from typing import Any

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import DuplicateKeyError

from app.core.config import Settings
from app.core.errors import Conflict, Forbidden, ValidationFailed
from app.core.security import (
    create_access_token,
    hash_password,
    new_opaque_token,
    sha256,
    verify_password,
)
from app.core.util import oid, utcnow
from app.db.mongo import AUTH_TOKENS, INVITES, USERS
from app.db.redis import RedisClient

USERNAME_RE = re.compile(r"^[a-z0-9_.-]{3,32}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def new_user_doc(
    username: str,
    email: str,
    password_hash: str,
    name: str,
    role: str = "user",
    onboarding_step: int = 1,
) -> dict[str, Any]:
    now = utcnow()
    _id = ObjectId()
    return {
        "_id": _id,
        "user_id": str(_id),
        "username": username,
        "role": role,
        "disabled": False,
        "auth": {"email": email, "password_hash": password_hash, "password_changed_at": now},
        "name": name,
        "dob": None,
        "phone": None,
        "address": None,
        "employer": None,
        "profession": None,
        "hobbies": [],
        "shopping_prefs": {"household_stores": [], "apparel_brands": [], "other_stores": []},
        "travel_prefs": {"airlines": [], "places": [], "countries": [], "vacation_styles": []},
        "family": [],
        "onboarding_step": onboarding_step,
        "created_at": now,
        "updated_at": now,
    }


async def register(
    db: AsyncIOMotorDatabase,
    settings: Settings,
    *,
    username: str,
    email: str,
    password: str,
    name: str,
    invite_token: str | None = None,
    registration_open: bool = True,
) -> dict[str, Any]:
    username = username.strip().lower()
    email = email.strip().lower()
    errors = []
    if not USERNAME_RE.match(username):
        errors.append({"loc": ["username"], "msg": "3-32 chars: a-z, 0-9, _ . -"})
    if not EMAIL_RE.match(email):
        errors.append({"loc": ["email"], "msg": "Enter a valid email"})
    if len(password) < settings.min_password_length:
        errors.append(
            {"loc": ["password"], "msg": f"At least {settings.min_password_length} characters"}
        )
    if not name.strip():
        errors.append({"loc": ["name"], "msg": "Name is required"})
    if errors:
        raise ValidationFailed("Registration details are invalid", errors)

    invite = None
    if invite_token:
        invite = await db[INVITES].find_one(
            {"token_hash": sha256(invite_token), "used_at": None, "expires_at": {"$gt": utcnow()}}
        )
        if not invite:
            raise ValidationFailed("Invite link is invalid or expired")
    elif not registration_open:
        raise Forbidden("Registration is closed; ask the household owner for an invite")

    doc = new_user_doc(username, email, hash_password(password), name.strip())
    try:
        await db[USERS].insert_one(doc)
    except DuplicateKeyError as exc:
        raise Conflict("That username or email is already registered") from exc

    if invite:
        await db[INVITES].update_one(
            {"_id": invite["_id"]}, {"$set": {"used_at": utcnow(), "used_by": doc["user_id"]}}
        )
        await db[USERS].update_one(
            {"user_id": invite["owner_user_id"], "family.member_id": invite["member_id"]},
            {"$set": {"family.$.linked_user_id": doc["user_id"], "updated_at": utcnow()}},
        )
        await db[USERS].update_one(
            {"_id": doc["_id"]},
            {
                "$set": {
                    "linked_to": {
                        "owner_user_id": invite["owner_user_id"],
                        "member_id": invite["member_id"],
                    }
                }
            },
        )
    return doc


async def get_user_by_id(db: AsyncIOMotorDatabase, user_id: str) -> dict[str, Any] | None:
    key = oid(user_id)
    return await db[USERS].find_one({"_id": key}) if key else None


async def authenticate(db: AsyncIOMotorDatabase, login: str, password: str) -> dict | None:
    login = login.strip().lower()
    user = await db[USERS].find_one({"$or": [{"username": login}, {"auth.email": login}]})
    if not user or user.get("disabled"):
        # Burn similar time to avoid user enumeration by timing.
        verify_password(password, "$2b$12$" + "x" * 53)
        return None
    if not verify_password(password, user["auth"]["password_hash"]):
        return None
    await db[USERS].update_one({"_id": user["_id"]}, {"$set": {"last_login_at": utcnow()}})
    return user


async def check_login_rate(redis: RedisClient, key: str, limit: int) -> bool:
    """True if this caller may attempt a login now (fixed 60 s window)."""
    try:
        bucket = f"ratelimit:login:{key}"
        count = await redis.client.incr(bucket)
        if count == 1:
            await redis.client.expire(bucket, 60)
        return count <= limit
    except Exception:  # noqa: BLE001 - never lock users out because Redis is down
        return True


async def issue_tokens(db: AsyncIOMotorDatabase, user: dict, settings: Settings) -> tuple[str, str]:
    access = create_access_token(user["user_id"], user.get("role", "user"), settings)
    raw, token_hash = new_opaque_token()
    now = utcnow()
    await db[AUTH_TOKENS].insert_one(
        {
            "token_hash": token_hash,
            "user_id": user["user_id"],
            "created_at": now,
            "expires_at": now + timedelta(days=settings.refresh_token_days),
        }
    )
    return access, raw


async def rotate_refresh(
    db: AsyncIOMotorDatabase, raw: str, settings: Settings
) -> tuple[dict, str, str] | None:
    token = await db[AUTH_TOKENS].find_one_and_delete(
        {"token_hash": sha256(raw), "expires_at": {"$gt": utcnow()}}
    )
    if not token:
        return None
    user = await get_user_by_id(db, token["user_id"])
    if not user or user.get("disabled"):
        return None
    access, refresh = await issue_tokens(db, user, settings)
    return user, access, refresh


async def logout(db: AsyncIOMotorDatabase, raw_refresh: str | None) -> None:
    if raw_refresh:
        await db[AUTH_TOKENS].delete_one({"token_hash": sha256(raw_refresh)})


async def change_password(
    db: AsyncIOMotorDatabase, settings: Settings, user_id: str, current: str, new: str
) -> None:
    user = await get_user_by_id(db, user_id)
    if not user or not verify_password(current, user["auth"]["password_hash"]):
        raise ValidationFailed("Current password is incorrect")
    if len(new) < settings.min_password_length:
        raise ValidationFailed(f"New password needs {settings.min_password_length}+ characters")
    now = utcnow()
    await db[USERS].update_one(
        {"_id": user["_id"]},
        {
            "$set": {
                "auth.password_hash": hash_password(new),
                "auth.password_changed_at": now,
                "must_change_password": False,
                "updated_at": now,
            }
        },
    )
    await db[AUTH_TOKENS].delete_many({"user_id": user_id})
