"""v0.3: totals checks and tax split, card matching, market search, email/SMS alerts,
digests and recurring incoming payments (real PostgreSQL + Redis, Mongo mocked)."""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from httpx import AsyncClient

from app.api.v1.incoming import twilio_signature
from app.core.util import today, utcnow
from app.crawl.contracts import JOBS_STREAM, CrawlResultV1
from app.db.mongo import NOTIFICATIONS, USERS
from app.services import incoming, market, notify
from app.services.app_config import get_config, save_config
from app.services.crawl import handle_result

T = today()


def iso(days: int) -> str:
    return (T + timedelta(days=days)).isoformat()


async def _activate(ctx, username: str = "alex", phone: str | None = None) -> dict:
    """Mark the user active (signed in recently) and optionally give them a phone."""
    update = {"last_login_at": utcnow()}
    if phone:
        update |= {"phone": phone, "phone_e164": notify.e164(phone)}
    await ctx.db[USERS].update_one({"username": username}, {"$set": update})
    return await ctx.db[USERS].find_one({"username": username})


async def test_tax_split_checks_and_fix_totals(app_client: AsyncClient, auth: dict, ctx) -> None:
    body = {
        "store": "Kroger",
        "purchased_at": iso(-1),
        "items": [
            {"name": "Bananas", "unit_price": "1.29", "taxable": False},
            {"name": "Paper towels", "unit_price": "12.99"},
            {"name": "Sponges", "qty": 2, "unit_price": "2.50", "discount": "1.00"},
        ],
        "discount_total": "3.00",  # 1.00 on the sponges + a 2.00 store coupon
        "tax": "1.30",
        "total": "17.58",  # 18.28 of lines − 2.00 coupon + 1.30 tax
    }
    p = (await app_client.post("/api/v1/purchases", json=body, headers=auth)).json()
    assert p["totals_status"] == "ok", p["checks"]
    assert p["receipt_discount"] == "2.00" and p["tax_rate"] == "7.65"
    items = p["items"]
    assert items[0]["tax"] == "0.00"  # not taxed
    assert sum(Decimal(i["net"]) for i in items) == Decimal(p["paid"]) == Decimal("17.58")
    # Ledger lines carry each item's share, so the purchase adds up exactly
    rows = await ctx.pg.all(
        "SELECT amount FROM spend_ledger WHERE source_ref=:r ORDER BY line_no", r=p["id"]
    )
    assert sum(r["amount"] for r in rows) == Decimal("17.58")
    assert all(r["amount"] != 0 for r in rows) and len(rows) == 3  # no leftover tax line

    bad = dict(body, total="18.58")
    q = (await app_client.post("/api/v1/purchases", json=bad, headers=auth)).json()
    assert "totals_mismatch" in q["flags"] and q["totals_status"] == "check"
    t = (await app_client.get(f"/api/v1/purchases/{q['id']}/totals", headers=auth)).json()
    assert any(c["code"] == "total" and not c["ok"] for c in t["checks"])
    fixed = (
        await app_client.post(f"/api/v1/purchases/{q['id']}/fix-totals?mode=tax", headers=auth)
    ).json()
    assert fixed["total"] == "18.58" and fixed["tax"] == "2.30" and fixed["flags"] == []
    fixed = (
        await app_client.post(f"/api/v1/purchases/{q['id']}/fix-totals?mode=computed", headers=auth)
    ).json()
    assert fixed["total"] == "18.58"  # tax 2.30 now on file, so the lines agree


async def test_statement_line_links_to_later_purchase(
    app_client: AsyncClient, auth: dict, ctx
) -> None:
    csv_data = (
        "Transaction Date,Post Date,Description,Category,Type,Amount\n"
        f"{(T - timedelta(days=2)).strftime('%m/%d/%Y')},{T.strftime('%m/%d/%Y')},"
        "BEST BUY 00123,Shopping,Sale,-54.11\n"
    ).encode()
    r = await app_client.post(
        "/api/v1/statements/upload",
        headers=auth,
        files={"file": ("visa.csv", csv_data, "text/csv")},
        data={"card_last4": "4417"},
    )
    assert r.status_code == 202
    before = await ctx.pg.one("SELECT COUNT(*) AS n FROM spend_ledger WHERE source='statement'")
    assert before["n"] == 1
    # Receipt entered later, card unknown, one day off, total 1 cent off (rounding)
    p = (
        await app_client.post(
            "/api/v1/purchases",
            headers=auth,
            json={"store": "Best Buy", "purchased_at": iso(-1), "total": "54.10",
                  "items": [], "payment_mode": "card"},
        )
    ).json()  # fmt: skip
    assert p["card_last4"] == "4417"
    t = (await app_client.get(f"/api/v1/purchases/{p['id']}/totals", headers=auth)).json()
    assert t["card_match"]["merchant"].startswith("BEST BUY")
    after = await ctx.pg.one("SELECT COUNT(*) AS n FROM spend_ledger WHERE source='statement'")
    assert after["n"] == 0  # counted once, through the purchase


async def test_market_search_for_active_users(app_client: AsyncClient, auth: dict, ctx) -> None:
    config = await get_config(ctx.db)
    config.market.sources = [
        config.market.sources[0].model_copy(
            update={"name": "Shop", "api": None, "search_url": "https://shop.example/s?q={q}"}
        )
    ]
    await save_config(ctx.db, config, "test")
    p = (
        await app_client.post(
            "/api/v1/purchases",
            headers=auth,
            json={"store": "Target", "purchased_at": iso(-3), "return_days": 30, "tax": "0",
                  "items": [{"name": "Sony WH-1000XM5 Wireless Headphones",
                             "unit_price": "399.99"},
                            {"name": "AA batteries 8 pack", "unit_price": "9.99"}]},
        )
    ).json()  # fmt: skip
    tracked = await ctx.pg.all(
        "SELECT * FROM tracked_items WHERE purchase_id=:r ORDER BY line_no", r=p["id"]
    )
    assert len(tracked) == 2 and tracked[0]["url"] is None  # no link, still searched

    assert await market.dispatch(ctx) == 0  # user has not signed in recently: not active
    await _activate(ctx)
    assert await market.dispatch(ctx) == 2
    msgs = await ctx.crawl_redis.client.xrange(JOBS_STREAM)
    job = json.loads(msgs[-1][1]["payload"])
    assert job["kind"] == "market" and job["sources"][0]["search_url"].endswith("{q}")
    assert {i["query"] for i in job["items"]} >= {"AA batteries 8 pack"}

    result = CrawlResultV1(
        job_id=job["job_id"],
        kind="market",
        tracked_item_id=str(tracked[0]["id"]),
        ok=True,
        observed_at=datetime.now(UTC),
        offers=[
            {"source": "Shop", "retailer": "Shop", "url": "https://shop.example/p/1",
             "title": "Sony WH1000XM5 Noise Cancelling Headphones", "price": "349.00"},
            {"source": "Shop", "retailer": "Shop", "url": "https://shop.example/p/2",
             "title": "Sony WH Series Wireless Headphones", "price": "199.00"},
            {"source": "Shop", "retailer": "Shop", "url": "https://shop.example/p/3",
             "title": "Garden hose 50 ft", "price": "19.00"},
        ],
    )  # fmt: skip
    await handle_result(ctx, result, await get_config(ctx.db))
    offers = await ctx.pg.all("SELECT * FROM market_offers ORDER BY price")
    assert [(o["match"], o["price"]) for o in offers] == [
        ("similar", Decimal("199.00")),
        ("identical", Decimal("349.00")),
    ]
    alert = await ctx.pg.one("SELECT * FROM alerts WHERE kind='price_match'")
    assert alert and "$50.99 cheaper" in alert["title"]
    await handle_result(ctx, result, await get_config(ctx.db))  # same price again: no new alert
    n = await ctx.pg.one("SELECT COUNT(*) AS n FROM alerts WHERE kind='price_match'")
    assert n["n"] == 1

    data = (await app_client.get("/api/v1/returns/open", headers=auth)).json()
    assert data["count"] == 1
    assert data["items"][0]["best_offer"]["price"] == "349.00"  # identical beats similar
    m = (await app_client.get(f"/api/v1/purchases/{p['id']}/market", headers=auth)).json()
    assert len(m["items"][0]["offers"]) == 2

    # Past the return window: tracking stops and the item is not searched any more
    await ctx.pg.execute(
        "UPDATE tracked_items SET return_by = CAST(:d AS date), next_market_at = now()",
        d=T - timedelta(days=2),  # closed in every time zone
    )
    assert await market.dispatch(ctx) == 0
    active = await ctx.pg.one("SELECT COUNT(*) AS n FROM tracked_items WHERE active")
    assert active["n"] == 0


async def test_alert_emails_return_reminders_and_prefs(
    app_client: AsyncClient, auth: dict, ctx
) -> None:
    from app.services import alerts

    for days_left in (7, 2, 1, 0, 5):
        await app_client.post(
            "/api/v1/purchases",
            headers=auth,
            json={"store": f"Store{days_left}", "purchased_at": iso(-3),
                  "return_by": iso(days_left), "total": "10.00", "items": []},
        )  # fmt: skip
    await alerts.daily_reminders(ctx)
    rows = await ctx.pg.all("SELECT title FROM alerts WHERE kind='return_due' ORDER BY title")
    titles = " | ".join(r["title"] for r in rows)
    assert len(rows) == 4 and "Store5" not in titles  # 7, 2, 1 and the last day only
    assert "Today is the last day" in titles and "closes tomorrow" in titles

    assert await notify.deliver_alerts(ctx) == 0  # not an active user yet: nothing sent
    await ctx.pg.execute("UPDATE alerts SET notified_at=NULL")
    await _activate(ctx, phone="(512) 555-0142")
    await app_client.put(
        "/api/v1/notifications/prefs",
        headers=auth,
        json={"email": True, "sms": True, "returns": True},
    )
    sent = await notify.deliver_alerts(ctx)
    out = await ctx.db[NOTIFICATIONS].find().to_list(None)
    emails = [o for o in out if o["channel"] == "email"]
    texts = [o for o in out if o["channel"] == "sms"]
    assert sent == len(out) and len(emails) == 4
    assert {o["status"] for o in out} == {"logged"}  # no SMTP/Twilio in tests
    assert len(texts) == 2 and texts[0]["to"] == "+15125550142"  # only tomorrow + last day
    assert await notify.deliver_alerts(ctx) == 0  # each alert once

    # Switching reminders off stops them
    await app_client.put(
        "/api/v1/notifications/prefs", headers=auth, json={"email": True, "returns": False}
    )
    user = await ctx.db[USERS].find_one({"username": "alex"})
    res = await notify.send(ctx, user, kind="return_due", dedupe_key="x", subject="s", text="t")
    assert res == []
    mine = (await app_client.get("/api/v1/notifications", headers=auth)).json()
    assert len(mine) == len(out) and "html" not in mine[0]


async def test_daily_and_weekly_digests(app_client: AsyncClient, auth: dict, ctx) -> None:
    await app_client.post(
        "/api/v1/purchases",
        headers=auth,
        json={"store": "Nike", "purchased_at": iso(-3), "return_by": iso(3),
              "items": [{"name": "Shoes", "unit_price": "120"}], "tax": "0"},
    )  # fmt: skip
    await _activate(ctx)
    config = await get_config(ctx.db)
    hour = config.notifications.digest_hour
    weekday = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"].index(
        config.notifications.weekly_day
    )
    monday = datetime(2026, 12, 21, hour, 5) + timedelta(days=weekday)
    assert await notify.digests(ctx, monday.replace(hour=(hour + 1) % 24)) == 0  # wrong hour
    assert await notify.digests(ctx, monday) == 2  # daily + weekly
    assert await notify.digests(ctx, monday) == 0  # once per day / week
    docs = await ctx.db[NOTIFICATIONS].find().to_list(None)
    kinds = {d["kind"] for d in docs}
    assert kinds == {"daily_digest", "weekly_digest"}
    daily = next(d for d in docs if d["kind"] == "daily_digest")
    assert "Shoes" in daily["html"] and "Shoes" in daily["body"]


async def test_incoming_payments_flow(app_client: AsyncClient, auth: dict, ctx) -> None:
    await _activate(ctx, phone="512-555-0100")
    config = await get_config(ctx.db)
    config.notifications.payment_prompt_hour = 0  # send checks whenever the job runs
    await save_config(ctx.db, config, "test")
    start = (T - timedelta(days=90)).isoformat()

    def day(offset: int) -> int:
        return (T + timedelta(days=offset)).day

    rent = (
        await app_client.post(
            "/api/v1/incoming-payments",
            headers=auth,
            json={"kind": "rent", "payer": "Tenant 2B", "amount": "2400", "expected_day": day(-1),
                  "start_date": start, "alert_sms": True,
                  "last_received_date": (T - timedelta(days=31)).isoformat()},
        )
    ).json()  # fmt: skip
    assert rent["state"] in ("pending", "due_today") and rent["cycle_due"]
    late = (
        await app_client.post(
            "/api/v1/incoming-payments",
            headers=auth,
            json={"kind": "interest", "payer": "Ally CD", "amount": "86.40",
                  "expected_day": day(-9), "start_date": start,
                  "last_received_date": (T - timedelta(days=40)).isoformat()},
        )
    ).json()  # fmt: skip
    assert late["state"] == "overdue"  # 9 days without confirmation: Due
    bad = await app_client.post(
        "/api/v1/incoming-payments",
        headers=auth,
        json={"kind": "rent", "payer": "", "amount": "10", "expected_day": 40},
    )
    assert bad.status_code == 422

    stats = await incoming.process(ctx)
    assert stats["prompts"] == 1  # the overdue one is past the daily-check week
    sent = await ctx.db[NOTIFICATIONS].find({"kind": "payment_check"}).to_list(None)
    assert {s["channel"] for s in sent} == {"email", "sms"}
    code = sent[0]["ref"]["reply_code"]
    assert f"[HL-{code}]" in next(s for s in sent if s["channel"] == "email")["subject"]
    assert (await incoming.process(ctx))["prompts"] == 0  # once a day

    # Replies: "NO" keeps it open, "YES <code>" by SMS confirms it
    ok, msg = await incoming.handle_reply(ctx, "sms", "+15125550100", "no " + code)
    assert ok and "not received" in msg
    ok, msg = await incoming.handle_reply(ctx, "sms", "+15125550100", "yes")
    assert not ok and "several" in msg  # two open checks: needs the code
    ok, _ = await incoming.handle_reply(ctx, "sms", "+19999999999", f"YES {code}")
    assert not ok  # stranger's phone
    ok, msg = await incoming.handle_reply(ctx, "sms", "(512) 555-0100", f"YES {code}")
    assert ok and "received" in msg
    rows = {
        p["payer"]: p
        for p in (await app_client.get("/api/v1/incoming-payments", headers=auth)).json()
    }
    assert rows["Tenant 2B"]["state"] == "received"
    assert rows["Tenant 2B"]["last_received_date"] == T.isoformat()

    # Email reply to the overdue one, matched by sender + code in the subject
    c = await ctx.pg.one("SELECT * FROM incoming_cycles WHERE status='overdue'")
    ok, _ = await incoming.handle_reply(
        ctx,
        "email",
        "Alex <alex@example.com>",
        f"Yes got it {T.month}/{T.day}\n> quoted",
        f"Re: Did you receive [HL-{c['reply_code']}]",
    )
    assert ok
    s = (await app_client.get("/api/v1/incoming-payments/summary", headers=auth)).json()
    assert s["overdue"] == [] and s["awaiting"] == []
    done = await ctx.pg.one("SELECT status FROM alerts WHERE kind='payment_overdue'")
    assert done["status"] == "done"


async def test_payment_overdue_after_week_of_checks(ctx) -> None:
    await ctx.db[USERS].insert_one(
        {"user_id": "u1", "username": "u1", "auth": {"email": "u1@example.com"}}
    )
    p = await incoming.create(
        ctx, "u1", {"kind": "fee", "payer": "Client", "amount": "50", "expected_day": T.day,
                    "start_date": T - timedelta(days=60)},
    )  # fmt: skip
    assert p["state"] == "due_today"
    # A week later with no answer -> overdue, alert raised once
    await ctx.pg.execute(
        "UPDATE incoming_cycles SET due_date = CAST(:d AS date)", d=T - timedelta(days=8)
    )
    stats = await incoming.process(ctx)
    assert stats["overdue"] == 1
    alert = await ctx.pg.one("SELECT * FROM alerts WHERE kind='payment_overdue'")
    assert "overdue" in alert["title"]


async def test_inbound_endpoints_check_signatures(app_client: AsyncClient, ctx) -> None:
    from pydantic import SecretStr

    ctx.settings.twilio_auth_token = SecretStr("tok")
    params = {"From": "+15550001111", "Body": "YES ABC234"}
    r = await app_client.post(
        "/api/v1/inbound/sms", data=params, headers={"X-Twilio-Signature": "wrong"}
    )
    assert r.status_code == 403
    sig = twilio_signature("http://localhost:8000/api/v1/inbound/sms", params, "tok")
    r = await app_client.post(
        "/api/v1/inbound/sms", data=params, headers={"X-Twilio-Signature": sig}
    )
    assert r.status_code == 200 and "<Message>" in r.text and "match" in r.text
    r = await app_client.post("/api/v1/inbound/email", json={"from": "a@b.c", "text": "yes"})
    assert r.status_code == 403  # no INBOUND_SECRET configured
    ctx.settings.twilio_auth_token = SecretStr("")


async def test_confirm_link_and_web_pages(app_client: AsyncClient, ctx) -> None:
    from app.cli.seed import TEST, ensure_user, seed_demo, seed_profile
    from tests.integration.test_web_and_seed import login_form

    user, _ = await ensure_user(ctx, TEST, "user", 1)
    members = await seed_profile(ctx, user["user_id"])
    await seed_demo(ctx, user["user_id"], members)
    uid = user["user_id"]
    att = await incoming.attention(ctx, uid)
    assert [c["payer"] for c in att["overdue"]] == ["Tenant, 12 Oak St #2B"]
    assert [c["payer"] for c in att["awaiting"]] == ["Ally Bank CD"]

    # Emailed link: GET only shows a button (mail scanners must not confirm), POST confirms
    c = dict(att["awaiting"][0])
    tok = incoming.token(ctx.settings, c, "yes")
    page = await app_client.get(f"/r/pay/{tok}")
    assert page.status_code == 200 and "Yes, I received it" in page.text
    still = await ctx.pg.one("SELECT status FROM incoming_cycles WHERE id=:i", i=c["id"])
    assert still["status"] == "pending"
    done = await app_client.post(f"/r/pay/{tok}", data={"received": "yes", "on": T.isoformat()})
    assert done.status_code == 200 and "marked received" in done.text
    assert (await app_client.get("/r/pay/not-a-token")).status_code == 404

    assert await login_form(app_client, "test", "test") == "/"
    home = await app_client.get("/")
    assert "due-banner" in home.text and "Tenant, 12 Oak St #2B" in home.text
    assert "still returnable" in home.text
    pay = await app_client.get("/payments")
    assert pay.status_code == 200 and "row-due" in pay.text and "Card referral bonus" in pay.text
    hx = {"HX-Request": "true", "Origin": "http://test"}
    row = await app_client.post(
        "/payments",
        headers=hx,
        data={"kind": "referral", "payer": "Friend", "amount": "25", "expected_day": "3",
              "start_date": T.isoformat(), "alert_email": "true"},
    )  # fmt: skip
    assert row.status_code == 200 and "Friend" in row.text and "<tr" in row.text
    pid = row.text.split('id="pay-')[1].split('"')[0]
    edit = await app_client.get(f"/payments/{pid}/row?edit=true")
    assert 'name="payer"' in edit.text
    saved = await app_client.post(
        f"/payments/{pid}",
        headers=hx,
        data={"kind": "referral", "payer": "Friend B", "amount": "30", "expected_day": "3",
              "frequency": "monthly", "start_date": T.isoformat()},
    )  # fmt: skip
    assert "Friend B" in saved.text and "Off" in saved.text  # both alert boxes unchecked
    err = await app_client.post(
        f"/payments/{pid}", headers=hx, data={"payer": "", "amount": "x", "expected_day": "3"}
    )
    assert "invalid" in err.text
    gone = await app_client.post(f"/payments/{pid}/delete", headers=hx)
    assert gone.text == ""

    purchases_page = await app_client.get("/purchases")
    assert "Cheaper elsewhere" in purchases_page.text and "$339.99" in purchases_page.text
    assert "check totals" in purchases_page.text  # the Walgreens demo receipt
    wal = await ctx.db["purchasehistory"].find_one({"store": "Walgreens"})
    detail = await app_client.get(f"/purchases/{wal['_id']}")
    assert "Keep receipt total, work out tax" in detail.text
    fix = await app_client.post(
        f"/purchases/{wal['_id']}/fix-totals",
        data={"mode": "tax"},
        headers={"Origin": "http://test"},
    )
    assert fix.status_code == 303
    detail = await app_client.get(f"/purchases/{wal['_id']}")
    assert "Adds up" in detail.text
    kroger = await ctx.db["purchasehistory"].find_one({"store": "Kroger"})
    detail = await app_client.get(f"/purchases/{kroger['_id']}")
    assert "Tax share" in detail.text and "no tax" in detail.text and "Adds up" in detail.text

    prof = await app_client.get("/profile")
    assert 'id="notifications"' in prof.text
    r = await app_client.post(
        "/profile/notifications",
        data={"email": "true", "sms": "true", "daily": "true", "phone": "512 555 0199"},
        headers={"Origin": "http://test"},
    )
    assert r.status_code == 303
    doc = await ctx.db[USERS].find_one({"user_id": uid})
    assert doc["phone_e164"] == "+15125550199" and doc["notify"]["weekly"] is False
    r = await app_client.post("/profile/notifications/test", headers={"Origin": "http://test"})
    assert "logged" in r.headers["location"]
    assert date.fromisoformat(T.isoformat()) == T
