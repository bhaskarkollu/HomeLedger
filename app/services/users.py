"""Profile, onboarding steps, family members and invites."""

from datetime import timedelta
from typing import Any

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.config import Settings
from app.core.errors import NotFound, ValidationFailed
from app.core.security import new_opaque_token
from app.core.util import as_date, split_csv, to_mongo, utcnow, valid_timezone
from app.db.mongo import INVITES, USERS

HOBBIES = ["movies", "games", "gym", "sports", "magazines", "trekking", "travel"]
RELATIONSHIPS = ["spouse", "partner", "son", "daughter", "parent", "sibling", "other"]
VACATION_STYLES = ["beach", "city", "mountains", "road trip", "cruise", "theme parks", "camping"]
ONBOARDING_STEPS = {1: "About you", 2: "Hobbies", 3: "Shopping", 4: "Travel", 5: "Family"}
DONE = 6


def _address(data: dict[str, Any], prefix: str = "") -> dict[str, str] | None:
    keys = ["line1", "line2", "city", "state", "postal_code", "country"]
    addr = {k: str(data.get(prefix + k, "") or "").strip() for k in keys}
    if not any(addr.values()):
        return None
    addr["country"] = addr["country"] or "US"
    return addr


def clean_timezone(value: Any) -> str:
    tz = valid_timezone(str(value or ""))
    if not tz:
        raise ValidationFailed(
            "Choose a time zone from the list",
            [{"loc": ["timezone"], "msg": "Pick a time zone such as America/Chicago"}],
        )
    return tz


def step_update(step: int, data: dict[str, Any]) -> dict[str, Any]:
    """Translate a step's form/API payload into a Mongo $set document."""
    if step == 1:
        if not str(data.get("name", "")).strip():
            raise ValidationFailed("Name is required", [{"loc": ["name"], "msg": "Required"}])
        tz = {"timezone": clean_timezone(data["timezone"])} if data.get("timezone") else {}
        return tz | {
            "name": str(data["name"]).strip(),
            "dob": to_mongo(as_date(data.get("dob"))),
            "phone": (data.get("phone") or "").strip() or None,
            "address": _address(
                data.get("address") or data, "" if data.get("address") else "addr_"
            ),
            "employer": (data.get("employer") or "").strip() or None,
            "profession": (data.get("profession") or "").strip() or None,
        }
    if step == 2:
        hobbies = split_csv(data.get("hobbies")) + split_csv(data.get("custom_hobbies"))
        return {"hobbies": sorted({h.lower() for h in hobbies})}
    if step == 3:
        return {
            "shopping_prefs": {
                "household_stores": split_csv(data.get("household_stores")),
                "apparel_brands": split_csv(data.get("apparel_brands")),
                "other_stores": split_csv(data.get("other_stores")),
            }
        }
    if step == 4:
        return {
            "travel_prefs": {
                "airlines": split_csv(data.get("airlines")),
                "places": split_csv(data.get("places")),
                "countries": split_csv(data.get("countries")),
                "vacation_styles": split_csv(data.get("vacation_styles")),
            }
        }
    if step == 5:
        return {}
    raise ValidationFailed(f"Unknown onboarding step {step}")


async def save_step(
    db: AsyncIOMotorDatabase, user_id: str, step: int, data: dict[str, Any]
) -> dict[str, Any]:
    update = step_update(step, data)
    user = await db[USERS].find_one({"user_id": user_id})
    if not user:
        raise NotFound("User not found")
    next_step = max(user.get("onboarding_step", 1), min(step + 1, DONE))
    update.update({"onboarding_step": next_step, "updated_at": utcnow()})
    _with_e164(update)
    await db[USERS].update_one({"user_id": user_id}, {"$set": update})
    return await db[USERS].find_one({"user_id": user_id})


async def update_profile(db: AsyncIOMotorDatabase, user_id: str, data: dict) -> dict:
    update: dict[str, Any] = {}
    for step in (1, 2, 3, 4):
        try:
            update.update(step_update(step, data))
        except ValidationFailed:
            if step == 1 and "name" in data:
                raise
    if data.get("timezone"):
        update["timezone"] = clean_timezone(data["timezone"])  # also when name isn't sent
    allowed = {k: v for k, v in update.items() if k in data or _section_present(k, data)}
    allowed["updated_at"] = utcnow()
    _with_e164(allowed)
    await db[USERS].update_one({"user_id": user_id}, {"$set": allowed})
    return await db[USERS].find_one({"user_id": user_id})


def _with_e164(update: dict[str, Any]) -> None:
    """Keep a normalised copy of the phone number for SMS and reply matching."""
    if "phone" in update:
        from app.services.notify import e164

        update["phone_e164"] = e164(update["phone"])


def _section_present(key: str, data: dict) -> bool:
    sections = {
        "hobbies": ["hobbies", "custom_hobbies"],
        "shopping_prefs": ["household_stores", "apparel_brands", "other_stores"],
        "travel_prefs": ["airlines", "places", "countries", "vacation_styles"],
        "address": ["address", "addr_line1", "addr_city"],
        "dob": ["dob"],
    }
    return any(k in data for k in sections.get(key, []))


# ----- family -------------------------------------------------------------


def member_doc(data: dict[str, Any]) -> dict[str, Any]:
    name = str(data.get("name", "")).strip()
    relationship = str(data.get("relationship", "other")).lower()
    errors = []
    if not name:
        errors.append({"loc": ["name"], "msg": "Required"})
    if relationship not in RELATIONSHIPS:
        errors.append({"loc": ["relationship"], "msg": f"One of {', '.join(RELATIONSHIPS)}"})
    if errors:
        raise ValidationFailed("Family member is invalid", errors)
    same = str(data.get("address_same_as_owner", "true")).lower() in ("true", "1", "on", "yes")
    return {
        "username": (data.get("username") or name.split()[0]).strip().lower(),
        "name": name,
        "dob": to_mongo(as_date(data.get("dob"))),
        "relationship": relationship,
        "address_same_as_owner": same,
        "address": None
        if same
        else _address(data.get("address") or data, "" if data.get("address") else "addr_"),
        "interests": split_csv(data.get("interests")),
    }


async def add_member(db: AsyncIOMotorDatabase, user_id: str, data: dict) -> dict:
    now = utcnow()
    member = {
        "member_id": str(ObjectId()),
        **member_doc(data),
        "linked_user_id": None,
        "created_at": now,
        "updated_at": now,
    }
    result = await db[USERS].update_one(
        {"user_id": user_id}, {"$push": {"family": member}, "$set": {"updated_at": now}}
    )
    if not result.matched_count:
        raise NotFound("User not found")
    return member


async def update_member(db: AsyncIOMotorDatabase, user_id: str, member_id: str, data: dict) -> dict:
    fields = member_doc(data)
    now = utcnow()
    result = await db[USERS].update_one(
        {"user_id": user_id, "family.member_id": member_id},
        {
            "$set": {
                **{f"family.$.{k}": v for k, v in fields.items()},
                "family.$.updated_at": now,
                "updated_at": now,
            }
        },
    )
    if not result.matched_count:
        raise NotFound("Family member not found")
    user = await db[USERS].find_one({"user_id": user_id})
    return next(m for m in user["family"] if m["member_id"] == member_id)


async def delete_member(db: AsyncIOMotorDatabase, user_id: str, member_id: str) -> None:
    result = await db[USERS].update_one(
        {"user_id": user_id},
        {"$pull": {"family": {"member_id": member_id}}, "$set": {"updated_at": utcnow()}},
    )
    if not result.modified_count:
        raise NotFound("Family member not found")


async def create_invite(
    db: AsyncIOMotorDatabase, settings: Settings, user_id: str, member_id: str
) -> tuple[str, dict]:
    user = await db[USERS].find_one({"user_id": user_id, "family.member_id": member_id})
    if not user:
        raise NotFound("Family member not found")
    raw, token_hash = new_opaque_token()
    now = utcnow()
    invite = {
        "token_hash": token_hash,
        "owner_user_id": user_id,
        "member_id": member_id,
        "created_at": now,
        "expires_at": now + timedelta(days=settings.invite_days),
        "used_at": None,
    }
    await db[INVITES].insert_one(invite)
    await db[USERS].update_one(
        {"user_id": user_id, "family.member_id": member_id},
        {"$set": {"family.$.invited_at": now}},
    )
    return raw, invite


def member_name_map(user_doc: dict) -> dict[str | None, str]:
    names: dict[str | None, str] = {
        None: user_doc.get("name") or user_doc["username"],
        "household": "Household",
    }
    for m in user_doc.get("family", []):
        names[m["member_id"]] = m["name"]
    return names


async def timezone_of(db: AsyncIOMotorDatabase, user_id: str) -> str:
    """A user's chosen time zone (or the household default) for jobs that serve them."""
    from app.core.util import user_timezone

    return user_timezone(await db[USERS].find_one({"user_id": user_id}, {"timezone": 1}))
