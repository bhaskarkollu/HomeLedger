"""Browser-style flows (forms + cookies) and the seed script."""

from httpx import AsyncClient

from app.cli.seed import ADMIN, TEST, ensure_user, seed_demo, seed_profile


async def login_form(client: AsyncClient, login: str, password: str) -> str:
    r = await client.post(
        "/login",
        data={"login": login, "password": password, "next": "/"},
        headers={"Origin": "http://test"},
    )
    assert r.status_code == 303, r.text
    return r.headers["location"]


async def test_seed_creates_accounts_and_demo_data(app_client: AsyncClient, ctx) -> None:
    admin, created = await ensure_user(ctx, ADMIN, "admin", 6)
    assert created and admin["must_change_password"] is True
    user, created = await ensure_user(ctx, TEST, "user", 1)
    assert created
    _, again = await ensure_user(ctx, TEST, "user", 1)
    assert again is False  # idempotent
    members = await seed_profile(ctx, user["user_id"])
    await seed_demo(ctx, user["user_id"], members)

    # test / test logs in through the API and sees demo data everywhere.
    tok = (
        await app_client.post("/api/v1/auth/login", json={"login": "test", "password": "test"})
    ).json()
    app_client.cookies.clear()
    h = {"Authorization": f"Bearer {tok['access_token']}"}
    assert tok["onboarding_step"] == 6
    summary = (await app_client.get("/api/v1/dashboard/summary", headers=h)).json()
    assert summary["returns_count"] >= 2
    assert summary["price_drop_total"] == "40.00"
    assert len(summary["deals"]) >= 3
    assert {e["title"] for e in summary["events"]} >= {"Maya's 10th birthday"}
    assert any(a["kind"] == "price_drop" for a in summary["alerts"])
    members_spend = {m["member"] for m in summary["spend"]["members"]}
    assert "Household" in members_spend
    watch = (await app_client.get("/api/v1/watchlist", headers=h)).json()
    assert {w["advice"] for w in watch} & {"BUY_NOW", "WAIT", "WAIT_FOR_SALE"}


async def test_web_login_redirects_and_pages_render(app_client: AsyncClient, ctx) -> None:
    user, _ = await ensure_user(ctx, TEST, "user", 1)
    members = await seed_profile(ctx, user["user_id"])
    await seed_demo(ctx, user["user_id"], members)
    await ensure_user(ctx, ADMIN, "admin", 6)

    r = await app_client.get("/purchases", headers={"Accept": "text/html"})
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=")
    page = await app_client.get("/login")
    assert "test</strong> / <strong>test" in page.text  # demo hint shown outside prod

    bad = await app_client.post("/login", data={"login": "test", "password": "x"})
    assert bad.status_code == 401 and "Wrong username" in bad.text
    assert await login_form(app_client, "test", "test") == "/"

    for path, marker in [
        ("/", "Deals for you"),
        ("/purchases", "Return window"),
        ("/purchases/new", "Add a purchase"),
        ("/spend", "By card"),
        ("/plans", "Insurance"),
        ("/watchlist", "iPad Air"),
        ("/family", "Maya User"),
        ("/profile", "Shopping"),
        ("/alerts", "dropped"),
        ("/onboarding/3", "Where do you shop"),
    ]:
        r = await app_client.get(path, headers={"Accept": "text/html"})
        assert r.status_code == 200, (path, r.text[:500])
        assert marker in r.text, path

    # Admin page is forbidden for normal users, with an HTML error page.
    r = await app_client.get("/admin", headers={"Accept": "text/html"})
    assert r.status_code == 403 and "Admin role required" in r.text

    # Manual purchase through the form
    r = await app_client.post(
        "/purchases/new",
        headers={"Origin": "http://test"},
        data={
            "store": "REI",
            "purchased_at": "2026-12-01",
            "payment_mode": "card",
            "owner_member_id": "",
            "kind": "retail",
            "items-0-name": "Headlamp",
            "items-0-qty": "1",
            "items-0-unit_price": "39.95",
            "tax": "3.20",
        },
    )
    assert r.status_code == 303 and r.headers["location"].startswith("/purchases/")
    detail = await app_client.get(r.headers["location"].split("?")[0])
    assert "Headlamp" in detail.text and "$43.15" in detail.text

    # Cross-site form posts are rejected
    r = await app_client.post(
        "/events/new",
        headers={"Origin": "https://evil.example"},
        data={"title": "x", "event_date": "2027-01-01"},
    )
    assert r.status_code == 403

    # Logout clears the session
    r = await app_client.post("/logout", headers={"Origin": "http://test"})
    assert r.status_code == 303
    app_client.cookies.clear()
    assert (await app_client.get("/", headers={"Accept": "text/html"})).status_code == 303

    # Admin sees the admin page and can save config through the form
    assert (
        await login_form(app_client, "admin", "admin")
        == "/profile/password?ok=Please+set+a+new+password"
    )
    r = await app_client.get("/admin", headers={"Accept": "text/html"})
    assert r.status_code == 200 and "default admin password" in r.text
    r = await app_client.post(
        "/admin/config",
        headers={"Origin": "http://test"},
        data={
            "return_policy_default_days": "21",
            "return_policies": "target = 90\nrei = 365",
            "merchant_categories": "rei = apparel",
            "deal_feeds": "",
            "pd_min_abs": "5",
            "pd_min_pct": "4",
            "rem_return_days": "5, 1",
            "rem_renewal_days": "30",
            "rem_event_days": "7",
            "flag_registration_open": "on",
            "flag_price_tracking": "on",
        },
    )
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    cfg = (await app_client.get("/api/v1/admin/config")).json()
    assert cfg["return_policies"] == {"target": 90, "rei": 365}
    assert cfg["reminders"]["return_days"] == [5, 1] and cfg["flags"]["email_alerts"] is False


async def test_register_and_onboarding_through_forms(app_client: AsyncClient) -> None:
    o = {"Origin": "http://test"}
    r = await app_client.post(
        "/register",
        headers=o,
        data={
            "name": "New Person",
            "username": "newbie",
            "email": "n@example.com",
            "password": "password123",
            "password2": "password123",
        },
    )
    assert r.status_code == 303 and r.headers["location"] == "/onboarding/1"
    r = await app_client.post(
        "/onboarding/1",
        headers=o,
        data={
            "name": "New Person",
            "addr_line1": "1 Elm",
            "addr_city": "Austin",
            "addr_state": "TX",
        },
    )
    assert r.headers["location"] == "/onboarding/2"
    r = await app_client.post("/onboarding/2", headers=o, data={"hobbies": ["gym", "movies"]})
    await app_client.post("/onboarding/3", headers=o, data={"household_stores": "HEB"})
    await app_client.post("/onboarding/4", headers=o, data={"airlines": "Southwest"})
    r = await app_client.post(
        "/family/add",
        headers=o,
        data={
            "name": "Kid Person",
            "relationship": "son",
            "address_same_as_owner": "true",
            "invite": "on",
            "next": "/onboarding/5",
        },
    )
    assert r.status_code == 303 and "invite_url" in r.headers["location"]
    r = await app_client.post("/onboarding/5", headers=o, data={})
    assert r.headers["location"].startswith("/?ok=")
    me = (await app_client.get("/api/v1/users/me")).json()
    assert me["onboarding_step"] == 6 and me["address"]["city"] == "Austin"
    assert me["hobbies"] == ["gym", "movies"] and me["family"][0]["name"] == "Kid Person"
