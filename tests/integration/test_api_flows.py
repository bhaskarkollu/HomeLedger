"""End-to-end API flows against real PostgreSQL + Redis (Mongo mocked)."""

from datetime import date, timedelta
from decimal import Decimal

from httpx import AsyncClient

from app.crawl.contracts import RESULTS_STREAM, CrawlResultV1
from tests.conftest import register

TODAY = date.today()


def iso(days: int) -> str:
    return (TODAY + timedelta(days=days)).isoformat()


async def test_register_login_refresh_logout(app_client: AsyncClient) -> None:
    await register(app_client, "sam")
    app_client.cookies.clear()
    bad = await app_client.post("/api/v1/auth/login", json={"login": "sam", "password": "nope"})
    assert bad.status_code == 401
    ok = await app_client.post(
        "/api/v1/auth/login", json={"login": "sam@example.com", "password": "password123"}
    )
    assert ok.status_code == 200
    tokens = ok.json()
    me = await app_client.get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert me.json()["username"] == "sam" and me.json()["email"] == "sam@example.com"
    app_client.cookies.clear()
    r = await app_client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert r.status_code == 200
    again = await app_client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert again.status_code == 401  # rotated: old refresh token is single-use
    out = await app_client.post(
        "/api/v1/auth/logout", json={"refresh_token": r.json()["refresh_token"]}
    )
    assert out.status_code == 204
    assert (await app_client.get("/api/v1/users/me")).status_code == 401


async def test_duplicate_and_invalid_registration(app_client: AsyncClient) -> None:
    await register(app_client, "dup")
    r = await app_client.post(
        "/api/v1/auth/register",
        json={
            "username": "dup",
            "email": "other@example.com",
            "password": "password123",
            "name": "X",
        },
    )
    assert r.status_code == 409
    r = await app_client.post(
        "/api/v1/auth/register",
        json={"username": "A!", "email": "bad", "password": "short", "name": ""},
    )
    assert r.status_code == 422 and len(r.json()["errors"]) == 4


async def test_onboarding_family_and_invite(app_client: AsyncClient, auth: dict) -> None:
    r = await app_client.put(
        "/api/v1/users/me/onboarding/1",
        headers=auth,
        json={
            "name": "Alex Morgan",
            "dob": "1985-05-05",
            "phone": "555-1",
            "address": {
                "line1": "1 Main",
                "city": "Atlanta",
                "state": "GA",
                "postal_code": "30301",
            },
            "employer": "Acme",
            "profession": "Engineer",
        },
    )
    assert r.status_code == 200 and r.json()["onboarding_step"] == 2
    await app_client.put(
        "/api/v1/users/me/onboarding/2",
        headers=auth,
        json={"hobbies": ["gym", "Travel"], "custom_hobbies": "chess"},
    )
    await app_client.put(
        "/api/v1/users/me/onboarding/3",
        headers=auth,
        json={"household_stores": "Costco, Target", "apparel_brands": ["Nike"]},
    )
    r = await app_client.put(
        "/api/v1/users/me/onboarding/4",
        headers=auth,
        json={"airlines": "Delta", "countries": "Japan"},
    )
    body = r.json()
    assert body["hobbies"] == ["chess", "gym", "travel"]
    assert body["shopping_prefs"]["household_stores"] == ["Costco", "Target"]
    assert body["travel_prefs"]["airlines"] == ["Delta"]

    m = await app_client.post(
        "/api/v1/family",
        headers=auth,
        json={"name": "Maya Morgan", "relationship": "daughter", "dob": "2016-12-28"},
    )
    assert m.status_code == 201
    member_id = m.json()["member_id"]
    r = await app_client.put("/api/v1/users/me/onboarding/5", headers=auth, json={})
    assert r.json()["onboarding_step"] == 6

    inv = await app_client.post(f"/api/v1/family/{member_id}/invite", headers=auth)
    token = inv.json()["token"]
    assert "/register?invite=" in inv.json()["invite_url"]
    maya = await register(app_client, "maya", invite=token)
    app_client.cookies.clear()
    fam = (await app_client.get("/api/v1/family", headers=auth)).json()
    assert fam[0]["linked_user_id"] == maya["user_id"]
    # invite is single-use
    r = await app_client.post(
        "/api/v1/auth/register",
        json={
            "username": "maya2",
            "email": "m2@example.com",
            "password": "password123",
            "name": "M",
            "invite": token,
        },
    )
    assert r.status_code == 422


async def test_purchase_crud_ledger_and_returns(app_client: AsyncClient, auth: dict, ctx) -> None:
    r = await app_client.post(
        "/api/v1/purchases",
        headers=auth,
        json={
            "store": "Best Buy",
            "purchased_at": iso(-3),
            "card_last4": "4417",
            "items": [
                {
                    "name": "Sony WH-1000XM5",
                    "qty": 1,
                    "unit_price": "399.99",
                    "url": "https://example.com/p/sony",
                }
            ],
            "tax": "35.60",
        },
    )
    assert r.status_code == 201, r.text
    p = r.json()
    assert p["total"] == "435.59" and p["return_by"] == iso(12) and p["category"] == "electronics"
    ledger = await ctx.pg.all("SELECT amount FROM spend_ledger WHERE source_ref=:r", r=p["id"])
    assert sum(x["amount"] for x in ledger) == Decimal("435.59")
    tracked = await ctx.pg.all("SELECT * FROM tracked_items WHERE purchase_id=:r", r=p["id"])
    assert len(tracked) == 1 and tracked[0]["baseline_price"] == Decimal("399.99")

    # Food receipt
    r = await app_client.post(
        "/api/v1/purchases",
        headers=auth,
        json={
            "store": "Olive Garden",
            "purchased_at": iso(-1),
            "food_items": [{"dish": "Alfredo", "qty": 2, "unit_price": "18.99", "serves": 4}],
            "tax": "3.00",
            "tip": "6.00",
        },
    )
    assert r.json()["kind"] == "food" and r.json()["total"] == "46.98"

    listing = (await app_client.get("/api/v1/purchases?category=electronics", headers=auth)).json()
    assert listing["total"] == 1
    returns = (await app_client.get("/api/v1/purchases/returns", headers=auth)).json()
    assert [x["id"] for x in returns] == [p["id"]] and returns[0]["days_left"] == 12

    kept = await app_client.post(f"/api/v1/purchases/{p['id']}/kept", headers=auth)
    assert kept.json()["kept"] is True
    assert (await app_client.get("/api/v1/purchases/returns", headers=auth)).json() == []

    upd = await app_client.put(f"/api/v1/purchases/{p['id']}", headers=auth, json={"tax": "0"})
    assert upd.json()["total"] == "399.99"
    ledger = await ctx.pg.all("SELECT amount FROM spend_ledger WHERE source_ref=:r", r=p["id"])
    assert sum(x["amount"] for x in ledger) == Decimal("399.99")

    assert (
        await app_client.delete(f"/api/v1/purchases/{p['id']}", headers=auth)
    ).status_code == 204
    assert await ctx.pg.all("SELECT 1 FROM spend_ledger WHERE source_ref=:r", r=p["id"]) == []
    assert (await app_client.get(f"/api/v1/purchases/{p['id']}", headers=auth)).status_code == 404


async def test_users_cannot_see_each_other(app_client: AsyncClient, auth: dict) -> None:
    p = (
        await app_client.post(
            "/api/v1/purchases", headers=auth, json={"store": "Kroger", "total": "10.00"}
        )
    ).json()
    other = await register(app_client, "eve")
    app_client.cookies.clear()
    eve = {"Authorization": f"Bearer {other['access_token']}"}
    assert (await app_client.get(f"/api/v1/purchases/{p['id']}", headers=eve)).status_code == 404
    assert (await app_client.get("/api/v1/purchases", headers=eve)).json()["total"] == 0


async def test_html_receipt_upload_parse_confirm(app_client: AsyncClient, auth: dict) -> None:
    html = (
        b"<html><body><h1>TARGET</h1><p>Atlanta, GA</p><p>"
        + iso(-2).encode()
        + b"</p><table><tr><td>DYSON V12 DETECT</td><td>649.99</td></tr>"
        b"<tr><td>CIRCLE OFFER</td><td>-20.00</td></tr>"
        b"<tr><td>SUBTOTAL</td><td>629.99</td></tr><tr><td>TAX</td><td>56.07</td></tr>"
        b"<tr><td>TOTAL</td><td>686.06</td></tr></table><p>VISA ending 4417</p></body></html>"
    )
    r = await app_client.post(
        "/api/v1/receipts/upload", headers=auth, files={"file": ("receipt.html", html, "text/html")}
    )
    assert r.status_code == 202, r.text
    rid = r.json()["id"]
    rec = (await app_client.get(f"/api/v1/receipts/{rid}", headers=auth)).json()
    assert rec["status"] == "parsed"
    assert rec["parsed"]["store"] == "Target" and rec["parsed"]["total"] == "686.06"
    assert rec["parsed"]["items"][0]["paid"] == "629.99"
    c = await app_client.post(
        f"/api/v1/receipts/{rid}/confirm", headers=auth, json={"owner_member_id": "household"}
    )
    assert c.status_code == 201 and c.json()["receipt_id"] == rid and c.json()["paid"] == "686.06"
    again = await app_client.post(f"/api/v1/receipts/{rid}/confirm", headers=auth, json={})
    assert again.status_code == 422
    f = await app_client.get(f"/api/v1/receipts/{rid}/file", headers=auth)
    assert f.status_code == 200 and f.headers["content-type"].startswith("text/html")


async def test_receipt_rejects_unknown_file_type(app_client: AsyncClient, auth: dict) -> None:
    r = await app_client.post(
        "/api/v1/receipts/upload",
        headers=auth,
        files={"file": ("x.exe", b"MZ\x90\x00binary", "application/octet-stream")},
    )
    assert r.status_code == 422


async def test_statement_import_dedupe_and_match(app_client: AsyncClient, auth: dict, ctx) -> None:
    p = (
        await app_client.post(
            "/api/v1/purchases",
            headers=auth,
            json={
                "store": "Best Buy",
                "purchased_at": iso(-5),
                "card_last4": "4417",
                "items": [{"name": "Cable", "unit_price": "20.00"}],
                "tax": "1.50",
            },
        )
    ).json()
    csv_data = (
        f"Transaction Date,Description,Category,Amount\n"
        f"{iso(-4)},BEST BUY 00123,Shopping,-21.50\n"
        f"{iso(-3)},NETFLIX.COM,Bills & Utilities,-22.99\n"
        f"{iso(-2)},UBER EATS,Food & Drink,-31.20\n"
    ).encode()
    r = await app_client.post(
        "/api/v1/statements/upload",
        headers=auth,
        files={"file": ("chase.csv", csv_data, "text/csv")},
        data={"card_last4": "4417", "nickname": "Visa"},
    )
    assert r.status_code == 202, r.text
    st = (await app_client.get("/api/v1/statements", headers=auth)).json()[0]
    assert st["status"] == "imported" and st["txn_count"] == 3
    txns = (await app_client.get("/api/v1/statements/transactions", headers=auth)).json()
    by_merchant = {t["merchant"]: t for t in txns}
    assert by_merchant["BEST BUY 00123"]["matched_purchase_id"] == p["id"]
    assert by_merchant["UBER EATS"]["category"] == "food"
    # Matched transaction is not double counted: ledger = purchase 21.50 + 22.99 + 31.20
    total = await ctx.pg.one("SELECT SUM(amount) AS s FROM spend_ledger")
    assert total["s"] == Decimal("75.69")
    # Re-import: everything skipped as duplicates
    await app_client.post(
        "/api/v1/statements/upload",
        headers=auth,
        files={"file": ("chase.csv", csv_data, "text/csv")},
        data={"card_last4": "4417"},
    )
    assert len((await app_client.get("/api/v1/statements/transactions", headers=auth)).json()) == 3
    netflix = by_merchant["NETFLIX.COM"]
    r = await app_client.put(
        f"/api/v1/statements/transactions/{netflix['id']}",
        headers=auth,
        json={"category": "subscriptions"},
    )
    assert r.status_code == 200
    cards = (await app_client.get("/api/v1/spend/cards", headers=auth)).json()
    assert {c["category"] for c in cards} >= {"subscriptions", "food"}


async def test_events_policies_watchlist_alerts(app_client: AsyncClient, auth: dict, ctx) -> None:
    ev = (
        await app_client.post(
            "/api/v1/events",
            headers=auth,
            json={"title": "Birthday", "kind": "birthday", "event_date": iso(14)},
        )
    ).json()
    item = await app_client.post(
        f"/api/v1/events/{ev['id']}/items",
        headers=auth,
        json={"title": "LEGO", "url": "https://example.com/p/lego", "target_price": "45"},
    )
    assert item.status_code == 201 and item.json()["tracked_item_id"]
    events = (await app_client.get("/api/v1/events", headers=auth)).json()
    assert events[0]["items"][0]["title"] == "LEGO"

    pol = await app_client.post(
        "/api/v1/policies",
        headers=auth,
        json={
            "kind": "auto",
            "provider": "GEICO",
            "premium": "812",
            "cycle": "semiannual",
            "expiry_date": iso(7),
            "auto_renew": True,
        },
    )
    assert pol.status_code == 201
    policies = (await app_client.get("/api/v1/policies", headers=auth)).json()
    assert policies[0]["annual_cost"] == "1624.00" and policies[0]["days_left"] == 7
    bad = await app_client.post("/api/v1/policies", headers=auth, json={"kind": "boat"})
    assert bad.status_code == 422

    w = (
        await app_client.post(
            "/api/v1/watchlist",
            headers=auth,
            json={"title": "iPad", "url": "https://example.com/p/ipad", "target_price": "499"},
        )
    ).json()
    await app_client.post(
        f"/api/v1/watchlist/{w['id']}/prices", headers=auth, json={"price": "549"}
    )
    await app_client.post(
        f"/api/v1/watchlist/{w['id']}/prices", headers=auth, json={"price": "489"}
    )
    adv = (await app_client.get(f"/api/v1/watchlist/{w['id']}/advice", headers=auth)).json()
    assert adv["action"] == "BUY_NOW"
    lst = (await app_client.get("/api/v1/watchlist", headers=auth)).json()
    assert lst[0]["current_price"] == "489.00"

    from app.services import alerts as alerts_svc

    await alerts_svc.daily_reminders(ctx)
    await alerts_svc.daily_reminders(ctx)  # idempotent
    alerts = (await app_client.get("/api/v1/alerts", headers=auth)).json()
    assert sorted(a["kind"] for a in alerts) == ["event_soon", "renewal_due"]  # 14 d / 7 d
    for a in alerts:
        r = await app_client.post(f"/api/v1/alerts/{a['id']}/dismiss", headers=auth)
        assert r.status_code == 200
    assert (await app_client.get("/api/v1/alerts", headers=auth)).json() == []


async def test_crawl_dispatch_and_ingest_creates_price_drop_alert(
    app_client: AsyncClient, auth: dict, ctx
) -> None:
    from app.crawl.contracts import JOBS_STREAM
    from app.services import crawl

    p = (
        await app_client.post(
            "/api/v1/purchases",
            headers=auth,
            json={
                "store": "Best Buy",
                "purchased_at": iso(-2),
                "items": [
                    {"name": "Sony", "unit_price": "399.99", "url": "https://example.com/p/sony"}
                ],
            },
        )
    ).json()
    sent = await crawl.dispatch_due(ctx)
    assert sent == 1
    jobs = await ctx.crawl_redis.client.xrange(JOBS_STREAM)
    assert len(jobs) == 1
    from app.crawl.contracts import CrawlJobV1

    job = CrawlJobV1.model_validate_json(jobs[0][1]["payload"])
    item = job.items[0]
    assert str(item.url) == "https://example.com/p/sony"
    # Claimed items are leased: a second dispatch sends nothing.
    assert await crawl.dispatch_due(ctx) == 0

    # The sandbox would publish this; we simulate it, plus one invalid message.
    result = CrawlResultV1(
        job_id=job.job_id,
        kind="price",
        tracked_item_id=item.tracked_item_id,
        ok=True,
        price=Decimal("359.99"),
        in_stock=True,
        source="jsonld",
        observed_at="2026-12-18T10:00:00Z",
    )
    await ctx.crawl_redis.client.xadd(RESULTS_STREAM, {"payload": result.model_dump_json()})
    await ctx.crawl_redis.client.xadd(RESULTS_STREAM, {"payload": '{"v": 1, "price": -5}'})
    handled = await crawl.ingest_results(ctx, block_ms=100)
    assert handled == 1
    returns = (await app_client.get("/api/v1/purchases/returns", headers=auth)).json()
    assert returns[0]["id"] == p["id"] and returns[0]["price_drop"] == "40.00"
    alerts = (await app_client.get("/api/v1/alerts", headers=auth)).json()
    assert alerts[0]["kind"] == "price_drop" and "40.00" in alerts[0]["title"]


async def test_dashboard_summary_and_spend(app_client: AsyncClient, auth: dict) -> None:
    await app_client.post(
        "/api/v1/purchases",
        headers=auth,
        json={
            "store": "Delta",
            "purchased_at": TODAY.isoformat(),
            "items": [{"name": "Flight", "unit_price": "246.20", "category": "travel"}],
        },
    )
    s = (await app_client.get("/api/v1/dashboard/summary", headers=auth)).json()
    assert s["spend"]["total"] == "246.20"
    seg = {x["group"]: x["amount"] for x in s["spend"]["members"][0]["segments"]}
    assert seg["Travel"] == "246.20"
    spend_year = (await app_client.get("/api/v1/dashboard/spend?period=year", headers=auth)).json()
    assert spend_year["total"] == "246.20"


async def test_admin_requires_role_and_updates_config(
    app_client: AsyncClient, auth: dict, ctx
) -> None:
    assert (await app_client.get("/api/v1/admin/config", headers=auth)).status_code == 403
    from app.cli.seed import ADMIN, ensure_user

    await ensure_user(ctx, ADMIN, "admin", 6)
    tok = (
        await app_client.post("/api/v1/auth/login", json={"login": "admin", "password": "admin"})
    ).json()
    app_client.cookies.clear()
    adm = {"Authorization": f"Bearer {tok['access_token']}"}
    cfg = (await app_client.get("/api/v1/admin/config", headers=adm)).json()
    cfg["return_policy_default_days"] = 45
    cfg["flags"]["registration_open"] = False
    r = await app_client.put("/api/v1/admin/config", headers=adm, json=cfg)
    assert r.status_code == 200 and r.json()["return_policy_default_days"] == 45
    closed = await app_client.post(
        "/api/v1/auth/register",
        json={
            "username": "late",
            "email": "late@example.com",
            "password": "password123",
            "name": "L",
        },
    )
    assert closed.status_code == 403
    users = (await app_client.get("/api/v1/admin/users", headers=adm)).json()
    alex = next(u for u in users if u["username"] == "alex")
    r = await app_client.put(
        f"/api/v1/admin/users/{alex['id']}", headers=adm, json={"disabled": True}
    )
    assert r.status_code == 200
    assert (await app_client.get("/api/v1/users/me", headers=auth)).status_code == 401
    me = next(u for u in users if u["username"] == "admin")
    r = await app_client.put(f"/api/v1/admin/users/{me['id']}", headers=adm, json={"role": "user"})
    assert r.status_code == 422  # cannot demote yourself
