"""Reset a user's password from the command line (for a lost or default admin password).

    docker compose exec web python -m app.cli.reset_password admin           # prompts twice
    docker compose exec web python -m app.cli.reset_password admin --temp    # temporary password
    docker compose exec web python -m app.cli.reset_password admin --default # back to admin/admin

The password is typed at a hidden prompt (never on the command line or in shell history).
All of the user's sessions are signed out. The account is re-enabled if it was disabled.
With --temp or --default the user must choose a new password at next login.
--default restores the seeded local password (admin -> admin, test -> test) and is refused
when ENVIRONMENT=prod.
"""

import argparse
import asyncio
import getpass
import secrets
import sys

from app.core.config import get_settings
from app.core.context import build_ctx, close_ctx
from app.core.security import hash_password
from app.core.util import utcnow
from app.db.mongo import AUTH_TOKENS, USERS
from app.services.app_config import audit

SEEDED_DEFAULTS = {"admin": "admin", "test": "test"}


async def reset(login: str, password: str, must_change: bool) -> str:
    ctx = build_ctx(get_settings())
    try:
        login = login.strip().lower()
        user = await ctx.db[USERS].find_one({"$or": [{"username": login}, {"auth.email": login}]})
        if not user:
            raise SystemExit(f"No user with username or email '{login}'.")
        now = utcnow()
        await ctx.db[USERS].update_one(
            {"_id": user["_id"]},
            {
                "$set": {
                    "auth.password_hash": hash_password(password),
                    "auth.password_changed_at": now,
                    "must_change_password": must_change,
                    "disabled": False,
                    "updated_at": now,
                }
            },
        )
        await ctx.db[AUTH_TOKENS].delete_many({"user_id": user["user_id"]})
        await audit(ctx.db, "cli", "user.password_reset", {"user_id": user["user_id"]})
        return user["username"]
    finally:
        await close_ctx(ctx)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "login", nargs="?", default="admin", help="username or email (default admin)"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--temp",
        action="store_true",
        help="generate a temporary password and require a change at next login",
    )
    mode.add_argument(
        "--default",
        action="store_true",
        help="restore the seeded local password (admin/admin, test/test); not in prod",
    )
    args = parser.parse_args()
    settings = get_settings()
    min_len = settings.min_password_length
    login = args.login.strip().lower()

    if args.default:
        if settings.environment == "prod":
            sys.exit("--default is disabled when ENVIRONMENT=prod; use --temp instead.")
        if login not in SEEDED_DEFAULTS:
            sys.exit(f"--default only applies to: {', '.join(SEEDED_DEFAULTS)}")
        password = SEEDED_DEFAULTS[login]
    elif args.temp:
        password = secrets.token_urlsafe(12)
    else:
        password = getpass.getpass("New password: ")
        if password != getpass.getpass("Repeat new password: "):
            sys.exit("Passwords do not match; nothing changed.")
        if len(password) < min_len:
            sys.exit(f"Password must be at least {min_len} characters; nothing changed.")

    username = asyncio.run(reset(login, password, must_change=args.temp or args.default))
    print(f"Password reset for '{username}'. All of their sessions were signed out.")
    if args.default:
        print(f"Password is now the local default: {password}")
        print("You will be asked to choose a new one at next login.")
    elif args.temp:
        print(f"Temporary password: {password}")
        print("They will be asked to choose a new one at next login.")


if __name__ == "__main__":
    main()
