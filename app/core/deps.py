"""FastAPI dependencies: stores, current user (bearer or cookie), roles."""

from dataclasses import dataclass, field
from typing import Annotated, Any

from fastapi import Depends, Request
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.config import Settings, get_settings
from app.core.errors import DomainError, Forbidden, Unauthorized
from app.core.security import decode_access_token
from app.core.util import set_timezone, user_timezone
from app.db.files import FileStore
from app.db.mongo import Mongo
from app.db.postgres import Postgres
from app.db.redis import RedisClient

ACCESS_COOKIE = "hl_access"
REFRESH_COOKIE = "hl_refresh"


def get_mongo(request: Request) -> Mongo:
    return request.app.state.mongo


def get_postgres(request: Request) -> Postgres:
    return request.app.state.postgres


def get_redis(request: Request) -> RedisClient:
    return request.app.state.redis


def get_files(request: Request) -> FileStore:
    return request.app.state.files


def get_mongo_db(mongo: Annotated[Mongo, Depends(get_mongo)]) -> AsyncIOMotorDatabase:
    return mongo.db


def get_app_settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or get_settings()


SettingsDep = Annotated[Settings, Depends(get_app_settings)]
MongoDep = Annotated[Mongo, Depends(get_mongo)]
PostgresDep = Annotated[Postgres, Depends(get_postgres)]
RedisDep = Annotated[RedisClient, Depends(get_redis)]
FilesDep = Annotated[FileStore, Depends(get_files)]
DbDep = Annotated[AsyncIOMotorDatabase, Depends(get_mongo_db)]


@dataclass
class CurrentUser:
    id: str
    username: str
    role: str
    name: str
    onboarding_step: int
    doc: dict[str, Any] = field(repr=False, default_factory=dict)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def member_ids(self) -> list[str]:
        return [m["member_id"] for m in self.doc.get("family", [])]


class LoginRequired(DomainError):
    """Raised by web dependencies; turned into a redirect to /login."""

    status = 401
    title = "Login required"


async def _resolve_user(request: Request, settings: Settings) -> CurrentUser | None:
    from app.services import auth as auth_service  # local import avoids a cycle

    db = request.app.state.mongo.db
    token = None
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
    token = token or request.cookies.get(ACCESS_COOKIE)

    payload = decode_access_token(token, settings) if token else None
    user_doc = None
    if payload:
        user_doc = await auth_service.get_user_by_id(db, payload["sub"])
    elif raw_refresh := request.cookies.get(REFRESH_COOKIE):
        rotated = await auth_service.rotate_refresh(db, raw_refresh, settings)
        if rotated:
            user_doc, access, refresh = rotated
            request.state.auth_cookies = (access, refresh)
    if not user_doc or user_doc.get("disabled"):
        set_timezone(None)
        return None
    # Everything "today"/"now" and every time shown for this request is in their zone
    set_timezone(user_timezone(user_doc))
    return CurrentUser(
        id=user_doc["user_id"],
        username=user_doc["username"],
        role=user_doc.get("role", "user"),
        name=user_doc.get("name") or user_doc["username"],
        onboarding_step=user_doc.get("onboarding_step", 1),
        doc=user_doc,
    )


def _settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or get_settings()


async def get_current_user(request: Request) -> CurrentUser:
    user = await _resolve_user(request, _settings(request))
    if user is None:
        raise Unauthorized("Valid access token required")
    request.state.user = user
    return user


async def get_web_user(request: Request) -> CurrentUser:
    user = await _resolve_user(request, _settings(request))
    if user is None:
        raise LoginRequired("Please log in")
    request.state.user = user
    return user


async def get_optional_web_user(request: Request) -> CurrentUser | None:
    user = await _resolve_user(request, _settings(request))
    request.state.user = user
    return user


async def require_admin(user: Annotated[CurrentUser, Depends(get_current_user)]) -> CurrentUser:
    if not user.is_admin:
        raise Forbidden("Admin role required")
    return user


async def require_web_admin(user: Annotated[CurrentUser, Depends(get_web_user)]) -> CurrentUser:
    if not user.is_admin:
        raise Forbidden("Admin role required")
    return user


UserDep = Annotated[CurrentUser, Depends(get_current_user)]
AdminDep = Annotated[CurrentUser, Depends(require_admin)]
WebUserDep = Annotated[CurrentUser, Depends(get_web_user)]
WebAdminDep = Annotated[CurrentUser, Depends(require_web_admin)]
OptionalWebUserDep = Annotated[CurrentUser | None, Depends(get_optional_web_user)]


def get_ctx(request: Request):  # -> Ctx (import kept local to avoid a cycle)
    return request.app.state.ctx


def _ctx_type():
    from app.core.context import Ctx

    return Ctx


CtxDep = Annotated[_ctx_type(), Depends(get_ctx)]
