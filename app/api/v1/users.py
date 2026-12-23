"""Users (profile, onboarding) and Family (members, invites)."""

from typing import Any

from fastapi import APIRouter, Body, Path, Request, status
from pydantic import BaseModel

from app.api.v1._common import CRUD_ERRORS, out
from app.core.deps import CtxDep, UserDep
from app.core.util import user_timezone
from app.services import users as users_service

router = APIRouter(tags=["Users"])
family = APIRouter(prefix="/family", tags=["Family"])


def profile(doc: dict) -> dict[str, Any]:
    keep = [
        "user_id",
        "username",
        "role",
        "name",
        "dob",
        "phone",
        "timezone",
        "address",
        "employer",
        "profession",
        "hobbies",
        "shopping_prefs",
        "travel_prefs",
        "family",
        "onboarding_step",
        "created_at",
        "updated_at",
    ]
    data = {k: doc.get(k) for k in keep}
    data["email"] = doc["auth"]["email"]
    data["timezone"] = user_timezone(doc)  # their choice, or the household default
    return out(data)


@router.get("/users/me", summary="Get my profile", responses=CRUD_ERRORS)
async def me(user: UserDep) -> dict:
    return profile(user.doc)


@router.put(
    "/users/me",
    summary="Update my profile",
    description="Any subset of profile fields: name, dob, phone, timezone (IANA name such "
    "as America/Chicago; all times are stored in UTC and shown in this zone), address{}, employer, "
    "profession, hobbies[], household_stores[], apparel_brands[], other_stores[], "
    "airlines[], places[], countries[], vacation_styles[].",
    responses=CRUD_ERRORS,
)
async def update_me(
    user: UserDep,
    ctx: CtxDep,
    body: dict[str, Any] = Body(
        examples=[
            {
                "name": "Alex Morgan",
                "hobbies": ["gym", "travel"],
                "household_stores": ["Costco", "Target"],
            }
        ]
    ),
) -> dict:
    return profile(await users_service.update_profile(ctx.db, user.id, body))


@router.put(
    "/users/me/onboarding/{step}",
    summary="Save an onboarding step (1-5)",
    description="1 about you · 2 hobbies · 3 shopping · 4 travel · 5 family "
    "(family members are added via /family; saving step 5 completes onboarding).",
    responses=CRUD_ERRORS,
)
async def save_step(
    user: UserDep,
    ctx: CtxDep,
    step: int = Path(ge=1, le=5),
    body: dict[str, Any] = Body(default_factory=dict),
) -> dict:
    return profile(await users_service.save_step(ctx.db, user.id, step, body))


class MemberIn(BaseModel):
    name: str
    username: str | None = None
    dob: str | None = None
    relationship: str = "other"
    address_same_as_owner: bool = True
    address: dict[str, str] | None = None
    interests: list[str] = []


@family.get("", summary="List family members", responses=CRUD_ERRORS)
async def list_family(user: UserDep) -> list[dict]:
    return out(user.doc.get("family", []))


@family.post(
    "", status_code=status.HTTP_201_CREATED, summary="Add a family member", responses=CRUD_ERRORS
)
async def add_member(body: MemberIn, user: UserDep, ctx: CtxDep) -> dict:
    return out(await users_service.add_member(ctx.db, user.id, body.model_dump()))


@family.put("/{member_id}", summary="Update a family member", responses=CRUD_ERRORS)
async def update_member(member_id: str, body: MemberIn, user: UserDep, ctx: CtxDep) -> dict:
    return out(await users_service.update_member(ctx.db, user.id, member_id, body.model_dump()))


@family.delete(
    "/{member_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a family member",
    responses=CRUD_ERRORS,
)
async def delete_member(member_id: str, user: UserDep, ctx: CtxDep) -> None:
    await users_service.delete_member(ctx.db, user.id, member_id)


@family.post(
    "/{member_id}/invite",
    summary="Create a register-as-user invite link",
    description="Returns a one-time link valid for 7 days. When the member registers "
    "with it, their account is linked to this member record.",
    responses=CRUD_ERRORS,
)
async def invite(member_id: str, request: Request, user: UserDep, ctx: CtxDep) -> dict:
    raw, inv = await users_service.create_invite(ctx.db, ctx.settings, user.id, member_id)
    link = str(request.base_url).rstrip("/") + f"/register?invite={raw}"
    return out({"invite_url": link, "token": raw, "expires_at": inv["expires_at"]})
