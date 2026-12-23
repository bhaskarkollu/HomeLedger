"""Times are stored in UTC and shown, counted and scheduled in each user's time zone."""

from datetime import UTC, datetime, timedelta

from httpx import AsyncClient

from app.core.util import earliest_today, to_local, today, use_timezone, utcnow
from app.db.mongo import NOTIFICATIONS, USERS
from app.services import alerts, incoming, notify
from app.services.app_config import get_config
from app.web.templating import f_date, f_when


def test_helpers_store_utc_show_local() -> None:
    instant = datetime(2026, 12, 23, 3, 30, tzinfo=UTC)
    with use_timezone("America/Chicago"):
        assert to_local(instant).strftime("%b %-d %H:%M") == "Dec 22 21:30"
        assert f_date(instant, "%b %-d %H:%M") == "Dec 22 21:30"
        assert f_when(instant).endswith("CST")
        # A calendar date kept as midnight UTC is not shifted to the previous day
        assert f_date(datetime(2026, 12, 23, tzinfo=UTC)) == "Dec 23, 2026"
    with use_timezone("Asia/Kolkata"):
        assert to_local(instant).strftime("%H:%M") == "09:00"
    with use_timezone("Pacific/Kiritimati"), use_timezone(None):
        assert today() == datetime.now(UTC).date()  # falls back to APP_TIMEZONE (UTC here)
    assert earliest_today() <= today()


async def test_profile_timezone_api_and_validation(
    app_client: AsyncClient, auth: dict, ctx
) -> None:
    me = (await app_client.get("/api/v1/users/me", headers=auth)).json()
    assert me["timezone"] == "UTC"  # household default until chosen
    bad = await app_client.put("/api/v1/users/me", headers=auth, json={"timezone": "Mars/Base"})
    assert bad.status_code == 422
    ok = await app_client.put("/api/v1/users/me", headers=auth, json={"timezone": "Asia/Kolkata"})
    assert ok.status_code == 200 and ok.json()["timezone"] == "Asia/Kolkata"
    doc = await ctx.db[USERS].find_one({"username": "alex"})
    assert doc["timezone"] == "Asia/Kolkata"
    # Stored timestamps stay UTC
    assert doc["updated_at"].utcoffset() == timedelta(0)
    data = (await app_client.get("/api/v1/returns/open", headers=auth)).json()
    assert data["as_of"].endswith(("Z", "+00:00"))


async def test_today_follows_the_signed_in_user(app_client: AsyncClient, auth: dict, ctx) -> None:
    # Pick a zone where it's already tomorrow (or still yesterday) compared with UTC
    zone = "Pacific/Kiritimati" if utcnow().hour >= 10 else "Pacific/Pago_Pago"
    await app_client.put("/api/v1/users/me", headers=auth, json={"timezone": zone})
    with use_timezone(zone):
        local_today = today()
    assert local_today != utcnow().date()
    p = (
        await app_client.post(
            "/api/v1/purchases",
            headers=auth,
            json={"store": "Target", "purchased_at": local_today.isoformat(),
                  "return_by": local_today.isoformat(), "total": "10.00", "items": []},
        )
    ).json()  # fmt: skip
    data = (await app_client.get("/api/v1/returns/open", headers=auth)).json()
    assert data["count"] == 1 and data["items"][0]["days_left"] == 0  # last day, locally
    # The reminders job counts days in the owner's zone too: "last day" today
    await alerts.daily_reminders(ctx)
    a = await ctx.pg.one("SELECT title, due_at FROM alerts WHERE ref_id=:r", r=p["id"])
    assert a["title"].startswith("Today is the last day")
    assert a["due_at"].utcoffset() == timedelta(0)


async def test_digest_goes_out_at_eight_local(ctx) -> None:
    for uid, tz in (("ny", "America/New_York"), ("in", "Asia/Kolkata")):
        await ctx.db[USERS].insert_one(
            {"user_id": uid, "username": uid, "timezone": tz, "last_login_at": utcnow(),
             "auth": {"email": f"{uid}@example.com"}}
        )  # fmt: skip
        await incoming.create(
            ctx, uid, {"kind": "rent", "payer": "T", "amount": "100", "expected_day": 1,
                       "start_date": today() - timedelta(days=90)},
        )  # fmt: skip
    hour = (await get_config(ctx.db)).notifications.digest_hour
    # 08:00 in New York (13:00 UTC in winter) is 18:30 in India: only New York gets it
    instant = datetime(2026, 12, 22, hour + 5, 5, tzinfo=UTC)
    await notify.digests(ctx, instant)
    got = {d["user_id"] for d in await ctx.db[NOTIFICATIONS].find().to_list(None)}
    assert got == {"ny"}
    # 08:00 in India is 02:30 UTC
    await notify.digests(ctx, datetime(2026, 12, 22, hour - 6, 35, tzinfo=UTC))
    got = {d["user_id"] for d in await ctx.db[NOTIFICATIONS].find().to_list(None)}
    assert got == {"ny", "in"}


async def test_web_pages_show_the_users_zone(app_client: AsyncClient, ctx) -> None:
    from tests.integration.test_web_and_seed import login_form

    r = await app_client.post(
        "/register",
        data={"username": "kim", "email": "kim@example.com", "name": "Kim", "password": "pw123456",
              "password2": "pw123456", "timezone": "Europe/Berlin"},
        headers={"Origin": "http://test"},
    )  # fmt: skip
    assert r.status_code == 303
    doc = await ctx.db[USERS].find_one({"username": "kim"})
    assert doc["timezone"] == "Europe/Berlin"
    assert await login_form(app_client, "kim", "pw123456") in ("/", "/onboarding/1")
    page = await app_client.get("/onboarding/1")
    assert 'name="timezone"' in page.text and "Europe/Berlin" in page.text
    p = await app_client.post(
        "/api/v1/purchases",
        json={"store": "Rewe", "purchased_at": today().isoformat(), "total": "5", "items": []},
        headers={"Origin": "http://test"},
    )
    detail = await app_client.get(f"/purchases/{p.json()['id']}")
    assert "CET" in detail.text  # created/updated shown in Berlin time
    prof = await app_client.post(
        "/profile", data={"name": "Kim", "timezone": "Nowhere/Land"},
        headers={"Origin": "http://test"},
    )  # fmt: skip
    assert prof.status_code in (303, 422)
    assert (await ctx.db[USERS].find_one({"username": "kim"}))["timezone"] == "Europe/Berlin"
