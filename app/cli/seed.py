"""Seed accounts and demo data. Idempotent: safe to run on every start.

    python -m app.cli.seed                 # admin/admin + test/test (+ demo data on first run)
    python -m app.cli.seed --reset-test    # wipe and re-create the test user's data
    python -m app.cli.seed --no-demo       # accounts only

Controlled by SEED_ADMIN, SEED_TEST_USER and SEED_DEMO_DATA in .env.
The default passwords are for local use only: both accounts are flagged to change password.
"""

import argparse
import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import structlog

from app.core.config import get_settings
from app.core.context import Ctx, build_ctx, close_ctx
from app.core.security import hash_password
from app.core.util import to_mongo, today, utcnow
from app.db.indexes import ensure_mongo_indexes
from app.db.mongo import AUTH_TOKENS, DEALS, NOTIFICATIONS, PURCHASES, RECEIPTS, USERS
from app.services import alerts, incoming, plans, purchases, users, watchlist
from app.services.app_config import ensure_config, get_config
from app.services.auth import new_user_doc

log = structlog.get_logger("seed")

ADMIN = {
    "username": "admin",
    "password": "admin",
    "email": "admin@homeledger.local",
    "name": "Administrator",
}
TEST = {
    "username": "test",
    "password": "test",
    "email": "test@homeledger.local",
    "name": "Test User",
}


class _NoJobs:
    async def enqueue(self, name: str, *args: Any) -> str:
        return "seed"


async def ensure_user(ctx: Ctx, spec: dict, role: str, onboarding_step: int) -> tuple[dict, bool]:
    existing = await ctx.db[USERS].find_one({"username": spec["username"]})
    if existing:
        return existing, False
    doc = new_user_doc(
        spec["username"],
        spec["email"],
        hash_password(spec["password"]),
        spec["name"],
        role=role,
        onboarding_step=onboarding_step,
    )
    doc["must_change_password"] = role == "admin"
    doc["seeded"] = True
    await ctx.db[USERS].insert_one(doc)
    log.info("user_created", username=spec["username"], role=role)
    return doc, True


async def wipe_user_data(ctx: Ctx, user_id: str) -> None:
    await ctx.db[PURCHASES].delete_many({"user_id": user_id})
    await ctx.db[RECEIPTS].delete_many({"user_id": user_id})
    await ctx.db[AUTH_TOKENS].delete_many({"user_id": user_id})
    await ctx.db[NOTIFICATIONS].delete_many({"user_id": user_id})
    for table in (
        "incoming_payments",
        "market_offers",
        "spend_ledger",
        "card_transactions",
        "card_statements",
        "alerts",
        "policies",
        "tracked_items",
        "events",
    ):
        await ctx.pg.execute(f"DELETE FROM {table} WHERE user_id = :u", u=user_id)  # noqa: S608


async def seed_profile(ctx: Ctx, user_id: str) -> dict[str, str]:
    await users.save_step(
        ctx.db,
        user_id,
        1,
        {
            "name": "Test User",
            "dob": "1986-04-12",
            "phone": "555-0100",
            "addr_line1": "100 Main St",
            "addr_city": "Atlanta",
            "addr_state": "GA",
            "addr_postal_code": "30301",
            "addr_country": "US",
            "employer": "Acme Corp",
            "profession": "Engineer",
        },
    )
    await users.save_step(ctx.db, user_id, 2, {"hobbies": ["gym", "movies", "travel", "trekking"]})
    await users.save_step(
        ctx.db,
        user_id,
        3,
        {
            "household_stores": "Costco, Target, Kroger",
            "apparel_brands": "Nike, Patagonia",
            "other_stores": "Best Buy, REI, Amazon",
        },
    )
    await users.save_step(
        ctx.db,
        user_id,
        4,
        {
            "airlines": "Delta, United",
            "places": "Denver",
            "countries": "Japan",
            "vacation_styles": ["mountains"],
        },
    )
    await ctx.db[USERS].update_one({"user_id": user_id}, {"$set": {"family": []}})
    spouse = await users.add_member(
        ctx.db,
        user_id,
        {
            "name": "Priya User",
            "username": "priya",
            "relationship": "spouse",
            "dob": "1988-03-04",
            "interests": "running, yoga",
        },
    )
    kid_dob = (today() + timedelta(days=10)).replace(year=today().year - 10)
    kid = await users.add_member(
        ctx.db,
        user_id,
        {
            "name": "Maya User",
            "username": "maya",
            "relationship": "daughter",
            "dob": kid_dob.isoformat(),
            "interests": "lego, art",
        },
    )
    await users.save_step(ctx.db, user_id, 5, {})
    return {"spouse": spouse["member_id"], "kid": kid["member_id"]}


async def seed_demo(ctx: Ctx, user_id: str, m: dict[str, str]) -> None:
    config = await get_config(ctx.db)
    members = list(m.values())
    t = today()

    def d(days: int) -> str:
        return (t + timedelta(days=days)).isoformat()

    demo_purchases = [
        {
            "store": "Target",
            "location": "Atlanta, GA",
            "purchased_at": d(-12),
            "payment_mode": "card",
            "card_last4": "4417",
            "owner_member_id": "household",
            "return_days": 14,
            "items": [
                {
                    "name": "Dyson V12 Detect",
                    "sku": "072-04-1188",
                    "qty": 1,
                    "unit_price": "649.99",
                    "discount": "20.00",
                    "category": "household",
                    "url": "https://example.com/demo/dyson-v12",
                },
                {
                    "name": "Paper towels",
                    "sku": "003-01-0447",
                    "qty": 1,
                    "unit_price": "18.99",
                    "category": "groceries",
                },
            ],
            "tax": "57.86",
        },
        {
            "store": "Best Buy",
            "location": "Atlanta, GA",
            "purchased_at": d(-9),
            "payment_mode": "card",
            "card_last4": "4417",
            "return_days": 15,
            "items": [
                {
                    "name": "Sony WH-1000XM5",
                    "sku": "6505727",
                    "qty": 1,
                    "unit_price": "399.99",
                    "category": "electronics",
                    "url": "https://example.com/demo/sony-xm5",
                }
            ],
            "tax": "35.60",
        },
        {
            "store": "Old Navy",
            "purchased_at": d(-16),
            "payment_mode": "card",
            "card_last4": "1004",
            "owner_member_id": m["kid"],
            "return_days": 45,
            "items": [
                {
                    "name": "Kids winter jacket",
                    "qty": 1,
                    "unit_price": "54.00",
                    "category": "apparel",
                }
            ],
            "tax": "4.81",
        },
        {
            "store": "Costco",
            "purchased_at": d(-4),
            "payment_mode": "card",
            "card_last4": "4417",
            "owner_member_id": "household",
            "return_days": 0,
            "items": [
                {"name": "Groceries", "qty": 1, "unit_price": "212.40", "category": "groceries"},
                {
                    "name": "Household supplies",
                    "qty": 1,
                    "unit_price": "86.20",
                    "category": "household",
                },
            ],
            "tax": "13.98",
        },
        {
            "kind": "food",
            "store": "Olive Garden",
            "location": "Atlanta, GA",
            "purchased_at": d(-3),
            "payment_mode": "card",
            "card_last4": "1004",
            "owner_member_id": "household",
            "food_items": [
                {"dish": "Chicken Alfredo", "qty": 2, "unit_price": "18.99", "serves": 4},
                {"dish": "Tour of Italy", "qty": 1, "unit_price": "22.49"},
                {"dish": "Lemonade", "qty": 2, "unit_price": "3.99"},
            ],
            "tax": "6.03",
            "tip": "14.00",
        },
        {
            "store": "Delta",
            "purchased_at": d(-8),
            "payment_mode": "card",
            "card_last4": "1004",
            "owner_member_id": m["spouse"],
            "return_days": 0,
            "category": "travel",
            "items": [
                {
                    "name": "ATL to DEN round trip",
                    "qty": 1,
                    "unit_price": "246.20",
                    "category": "travel",
                }
            ],
        },
        {
            "store": "Nike",
            "purchased_at": d(-20),
            "payment_mode": "card",
            "card_last4": "1004",
            "owner_member_id": m["spouse"],
            "return_days": 60,
            "items": [
                {
                    "name": "Pegasus 41 running shoes",
                    "qty": 1,
                    "unit_price": "140.00",
                    "discount": "28.00",
                    "category": "apparel",
                }
            ],
            "tax": "9.97",
        },
    ]
    for p in demo_purchases:
        await purchases.create(ctx.db, ctx.pg, user_id, {**p, "source": "manual"}, config, members)

    # Price history for return-window items: the Sony headphones dropped $40.
    now = utcnow()
    tracked = await ctx.pg.all(
        "SELECT * FROM tracked_items WHERE user_id=:u AND kind='return'", u=user_id
    )
    for item in tracked:
        if not item["url"]:
            continue  # no product page to check; still searched in other stores
        series = (
            [399.99, 399.99, 379.99, 359.99]
            if "Sony" in item["title"]
            else [float(item["baseline_price"])] * 3
        )
        for i, price in enumerate(series):
            await ctx.pg.execute(
                """INSERT INTO price_observations (tracked_item_id, observed_at, price, in_stock,
                       source) VALUES (:i, :t, :p, true, 'demo')""",
                i=item["id"],
                t=now - timedelta(days=len(series) - i),
                p=Decimal(str(price)),
            )
        await alerts.price_drop_check(ctx, item, Decimal(str(series[-1])))

    # Events with purchase lists
    bday = await plans.create_event(
        ctx,
        user_id,
        {
            "title": "Maya's 10th birthday",
            "kind": "birthday",
            "event_date": d(10),
            "member_ids": [m["kid"]],
            "budget": "200",
        },
        members,
    )
    lego = await plans.add_event_item(
        ctx,
        user_id,
        str(bday["id"]),
        {
            "title": "LEGO Botanicals set",
            "url": "https://example.com/demo/lego-botanicals",
            "budget": "60",
            "target_price": "45",
            "store": "Amazon",
        },
    )
    await plans.add_event_item(
        ctx, user_id, str(bday["id"]), {"title": "Art easel", "budget": "64", "store": "Target"}
    )
    await plans.add_event_item(
        ctx,
        user_id,
        str(bday["id"]),
        {"title": "Party supplies", "budget": "45", "store": "Party City"},
    )
    await plans.create_event(
        ctx,
        user_id,
        {
            "title": "Wedding anniversary",
            "kind": "anniversary",
            "event_date": d(27),
            "budget": "250",
        },
        members,
    )
    await plans.create_event(
        ctx,
        user_id,
        {"title": "Family ski trip, Denver", "kind": "trip", "event_date": d(56)},
        members,
    )

    # Policies and subscriptions
    for pol in [
        {
            "kind": "auto",
            "provider": "GEICO",
            "premium": "812",
            "cycle": "semiannual",
            "expiry_date": d(24),
            "auto_renew": True,
        },
        {
            "kind": "travel",
            "provider": "Allianz",
            "premium": "89",
            "cycle": "one_time",
            "expiry_date": d(45),
        },
        {
            "kind": "home",
            "provider": "State Farm",
            "premium": "1460",
            "cycle": "annual",
            "expiry_date": d(118),
            "auto_renew": True,
        },
        {
            "kind": "subscription",
            "provider": "Netflix",
            "name": "Premium",
            "premium": "22.99",
            "cycle": "monthly",
            "expiry_date": d(12),
            "auto_renew": True,
        },
    ]:
        await plans.create_policy(ctx, user_id, pol)

    # Watchlist with price history
    ipad = await watchlist.add(
        ctx,
        user_id,
        {
            "title": "iPad Air 11 inch",
            "url": "https://example.com/demo/ipad-air",
            "stores": "Best Buy, Costco",
            "target_price": "499",
        },
        members,
    )
    puff = await watchlist.add(
        ctx,
        user_id,
        {
            "title": "Patagonia Nano Puff",
            "url": "https://example.com/demo/nano-puff",
            "stores": "REI, Patagonia",
            "member_id": m["spouse"],
        },
        members,
    )
    for item, series in (
        (ipad, [599, 599, 579, 579, 549, 549, 529, 519, 499]),
        (puff, [239, 239, 229, 229, 219, 219, 209, 199]),
    ):
        for i, price in enumerate(series):
            await ctx.pg.execute(
                """INSERT INTO price_observations (tracked_item_id, observed_at, price, in_stock,
                       source) VALUES (:i, :t, :p, true, 'demo')""",
                i=item["id"],
                t=now - timedelta(days=(len(series) - i) * 9),
                p=Decimal(price),
            )
    lego_tracked = lego.get("tracked_item_id")
    if lego_tracked:
        for i, price in enumerate([59.99, 54.99, 39.99]):
            await ctx.pg.execute(
                """INSERT INTO price_observations (tracked_item_id, observed_at, price, in_stock,
                       source) VALUES (:i, :t, :p, true, 'demo')""",
                i=lego_tracked,
                t=now - timedelta(days=3 - i),
                p=Decimal(str(price)),
            )
    # Demo items point at example.com: keep them out of real crawling.
    await ctx.pg.execute(
        "UPDATE tracked_items SET next_check_at = now() + interval '3650 days' "
        "WHERE user_id=:u AND url LIKE 'https://example.com/demo/%'",
        u=user_id,
    )

    # Sample deals (clearly marked) so the dashboard has something to rank.
    for deal in [
        {
            "retailer": "Sample store",
            "title": "Peloton app 3-month trial (gym)",
            "price": "0.01",
            "tags": ["gym", "fitness"],
            "days": 2,
        },
        {
            "retailer": "Sample airline",
            "title": "Delta fares to Denver from $218",
            "price": "218",
            "list_price": "289",
            "tags": ["travel", "delta", "denver"],
            "days": 4,
        },
        {
            "retailer": "Sample store",
            "title": "Nike Pegasus 41 for Priya's runs",
            "price": "104",
            "list_price": "140",
            "tags": ["nike", "running", "apparel"],
            "days": 8,
        },
        {
            "retailer": "Sample store",
            "title": "Costco household restock: $15 off $100",
            "price": "85",
            "list_price": "100",
            "tags": ["costco", "household"],
            "days": 16,
        },
        {
            "retailer": "Sample store",
            "title": "LEGO Botanicals birthday gift set",
            "price": "39.99",
            "list_price": "59.99",
            "tags": ["lego", "birthday", "gift"],
            "days": 1,
        },
    ]:
        await ctx.db[DEALS].update_one(
            {
                "url": "https://example.com/demo/deal/"
                + deal["title"][:20].replace(" ", "-").lower()
            },
            {
                "$set": to_mongo(
                    {
                        "retailer": deal["retailer"],
                        "title": deal["title"],
                        "price": Decimal(deal["price"]),
                        "list_price": Decimal(deal["list_price"])
                        if deal.get("list_price")
                        else None,
                        "currency": "USD",
                        "tags": deal["tags"],
                        "source": "demo",
                        "expires_at": datetime.now(UTC) + timedelta(days=deal["days"]),
                        "updated_at": now,
                    }
                ),
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )

    # Card statement transactions (a subscription not covered by receipts).
    st = await ctx.pg.one(
        """INSERT INTO card_statements (user_id, issuer, card_last4, nickname, filename, status,
               period_start, period_end, txn_count)
           VALUES (:u, 'Amex', '1004', 'Amex Gold', 'demo-statement.csv', 'imported', :s, :e, 2)
           RETURNING id""",
        u=user_id,
        s=t - timedelta(days=30),
        e=t,
    )
    for merchant, amount, cat, days in [
        ("NETFLIX.COM", "22.99", "subscriptions", -6),
        ("SHELL OIL 5712", "48.30", "travel", -5),
    ]:
        row = await ctx.pg.one(
            """INSERT INTO card_transactions (statement_id, user_id, card_last4, txn_date,
                   merchant, amount, category, dedupe_hash)
               VALUES (:s, :u, '1004', :d, :m, :a, :c, :h) RETURNING id""",
            s=st["id"],
            u=user_id,
            d=t + timedelta(days=days),
            m=merchant,
            a=Decimal(amount),
            c=cat,
            h=f"demo-{merchant}",
        )
        await ctx.pg.execute(
            """INSERT INTO spend_ledger (user_id, member_id, source, source_ref, line_no,
                   txn_date, merchant, category, amount, card_last4)
               VALUES (:u, NULL, 'statement', :r, 0, :d, :m, :c, :a, '1004')""",
            u=user_id,
            r=str(row["id"]),
            d=t + timedelta(days=days),
            m=merchant,
            c=cat,
            a=Decimal(amount),
        )

    await seed_v03(ctx, user_id, members, config)
    await alerts.daily_reminders(ctx)
    log.info("demo_data_created", user=TEST["username"])


async def seed_v03(ctx: Ctx, user_id: str, members: list[str], config) -> None:
    """Demo data for v0.3: tax split, a totals warning, other-store offers, incoming payments."""
    t = today()
    # Active user with a phone, so digests and texts have somewhere to go
    await ctx.db[USERS].update_one(
        {"user_id": user_id},
        {"$set": {"last_login_at": utcnow(), "phone": "(512) 555-0142",
                  "phone_e164": "+15125550142"}},
    )  # fmt: skip
    # Grocery run with untaxed food lines: tax lands only on the taxed lines
    await purchases.create(
        ctx.db,
        ctx.pg,
        user_id,
        {
            "store": "Kroger",
            "location": "Austin, TX",
            "purchased_at": (t - timedelta(days=2)).isoformat(),
            "payment_mode": "card",
            "card_last4": "4417",
            "owner_member_id": "household",
            "return_days": 30,
            "items": [
                {
                    "name": "Bananas",
                    "qty": 1,
                    "unit_price": "1.29",
                    "taxable": False,
                    "category": "groceries",
                },
                {
                    "name": "Milk 2%",
                    "qty": 1,
                    "unit_price": "3.49",
                    "taxable": False,
                    "category": "groceries",
                },
                {
                    "name": "Paper towels 12 ct",
                    "qty": 1,
                    "unit_price": "12.99",
                    "category": "household",
                },
                {
                    "name": "Sponges",
                    "qty": 2,
                    "unit_price": "2.50",
                    "discount": "1.00",
                    "category": "household",
                },
            ],
            "discount_total": "3.00",
            "tax": "1.30",
            "total": "21.07",
            "source": "manual",
        },  # fmt: skip
        config,
        members,
    )
    # A receipt whose printed total doesn't add up (shows the "check totals" fixes)
    await purchases.create(
        ctx.db,
        ctx.pg,
        user_id,
        {
            "store": "Walgreens",
            "purchased_at": (t - timedelta(days=1)).isoformat(),
            "payment_mode": "card",
            "card_last4": "4417",
            "owner_member_id": "",
            "return_days": 30,
            "items": [
                {
                    "name": "Vitamin D3 2000 IU",
                    "qty": 1,
                    "unit_price": "11.99",
                    "category": "household",
                },
                {"name": "Toothpaste", "qty": 2, "unit_price": "4.49", "category": "household"},
            ],
            "tax": "1.73",
            "total": "23.70",
            "source": "manual",
        },  # fmt: skip
        config,
        members,
    )
    # Other stores: the same Sony headphones for less, and a similar cheaper model
    sony = await ctx.pg.one(
        "SELECT * FROM tracked_items WHERE user_id=:u AND kind='return' AND title LIKE 'Sony%'",
        u=user_id,
    )
    if sony:
        offers = [
            ("Example Electronics", "Sony WH1000XM5 Wireless Noise Cancelling Headphones - Black",
             "https://shop.example.com/p/sony-wh1000xm5", "339.99", "identical", "0.95",
             "Same model WH1000XM5"),
            ("Example Outlet", "Sony WH-CH720N Wireless Noise Canceling Headphones",
             "https://outlet.example.com/sony-wh-ch720n", "129.99", "similar", "0.62",
             "4 of 6 title words match; different model number"),
        ]  # fmt: skip
        for retailer, title, url, price, match, score, reason in offers:
            await ctx.pg.execute(
                """INSERT INTO market_offers (tracked_item_id, user_id, source, retailer, title,
                       url, price, in_stock, match, score, reason)
                   VALUES (:t, :u, 'demo', :r, :ti, :url, :p, true, :m, :s, :re)
                   ON CONFLICT DO NOTHING""",
                t=sony["id"],
                u=user_id,
                r=retailer,
                ti=title,
                url=url,
                p=Decimal(price),
                m=match,
                s=Decimal(score),
                re=reason,
            )
        await ctx.pg.execute(
            "UPDATE tracked_items SET last_market_at=now() WHERE id=:i", i=sony["id"]
        )
        from app.services import market

        await market._maybe_alert(
            ctx,
            dict(sony),
            "Example Electronics",
            offers[0][1],
            offers[0][2],
            Decimal("339.99"),
            "identical",
            config,
        )
    # Recurring incoming payments in each state
    month_ago = t - timedelta(days=200)

    def day(offset: int) -> int:
        return (t + timedelta(days=offset)).day

    specs = [
        # expected 10 days ago, never confirmed -> overdue ("Due" in red)
        {"kind": "rent", "payer": "Tenant, 12 Oak St #2B", "amount": "2400.00",
         "expected_day": day(-10), "start_date": month_ago, "alert_email": True,
         "alert_sms": True, "notes": "Zelle", "prev": -10},
        # expected 2 days ago -> waiting for confirmation (daily checks running)
        {"kind": "interest", "payer": "Ally Bank CD", "amount": "86.40",
         "expected_day": day(-2), "start_date": month_ago, "alert_email": True, "prev": -2},
        # received this cycle
        {"kind": "commission", "payer": "Acme Realty", "amount": "1250.00",
         "expected_day": day(-5), "frequency": "quarterly", "start_date": month_ago,
         "alert_email": True, "received": True},
        # coming up, ends in a few months
        {"kind": "referral", "payer": "Card referral bonus", "amount": "200.00",
         "expected_day": day(6), "start_date": month_ago,
         "until_date": t + timedelta(days=120), "alert_email": True, "prev": 6},
    ]  # fmt: skip
    for spec in specs:
        received_now = spec.pop("received", False)
        prev = spec.pop("prev", None)
        sched = {"frequency": "monthly", "until_date": None, **spec}
        due = incoming.latest_due(sched, t)
        if prev is not None and due:
            # Earlier payments arrived; only the one expected `prev` days from now is open
            spec["last_received_date"] = (
                incoming.latest_due(sched, due - timedelta(days=1)) if prev <= 0 else due
            )
        p = await incoming.create(ctx, user_id, spec)
        if received_now and due:
            c = await ctx.pg.one(
                "SELECT id FROM incoming_cycles WHERE payment_id=CAST(:i AS uuid) "
                "ORDER BY due_date DESC LIMIT 1",
                i=p["id"],
            )
            if c:
                await incoming.confirm(ctx, user_id, str(c["id"]), True, "web", due)
    await incoming.refresh(ctx, user_id)


async def run(reset_test: bool = False, demo: bool | None = None) -> None:
    settings = get_settings()
    ctx = build_ctx(settings)
    ctx.jobs = _NoJobs()
    try:
        await ensure_mongo_indexes(ctx.db)
        await ensure_config(ctx.db)
        if settings.seed_admin:
            await ensure_user(ctx, ADMIN, "admin", 6)
        if settings.seed_test_user:
            user, created = await ensure_user(ctx, TEST, "user", 1)
            if reset_test and not created:
                await wipe_user_data(ctx, user["user_id"])
            if created or reset_test:
                member_ids = await seed_profile(ctx, user["user_id"])
                want_demo = settings.seed_demo_data if demo is None else demo
                if want_demo:
                    await seed_demo(ctx, user["user_id"], member_ids)
        if settings.environment == "prod" and (settings.seed_admin or settings.seed_test_user):
            log.warning(
                "seeded_default_accounts_in_prod",
                advice="Log in as admin and change the password; set SEED_TEST_USER=false",
            )
    finally:
        await close_ctx(ctx)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--reset-test", action="store_true", help="wipe and re-create the test user's data"
    )
    parser.add_argument("--no-demo", action="store_true", help="accounts only, no demo data")
    args = parser.parse_args()
    asyncio.run(run(reset_test=args.reset_test, demo=False if args.no_demo else None))
    print("Seed complete. Accounts: admin/admin (admin), test/test (household with demo data).")


if __name__ == "__main__":
    main()
