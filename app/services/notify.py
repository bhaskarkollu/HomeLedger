"""Email and SMS notifications: outbox, senders, preferences, alert delivery and digests.

Every message is written to the Mongo `notifications` outbox first (unique per user,
channel and dedupe key, so a job that runs twice never sends twice), then delivered:

* email through SMTP (SMTP_HOST ...); with no SMTP host it is only logged ("logged")
* SMS through your own Twilio account (TWILIO_*); with no account it is only logged

Admins see every message under Admin -> Outbox; users see theirs under Profile.
"""

import asyncio
import re
import smtplib
import ssl
from datetime import datetime, timedelta
from decimal import Decimal
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Any

import structlog
from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.core.context import Ctx
from app.core.util import (
    as_date,
    from_mongo,
    local_now,
    local_tz,
    today,
    use_timezone,
    user_timezone,
    utcnow,
)
from app.db.mongo import NOTIFICATIONS, USERS
from app.services.app_config import AppConfig, get_config

log = structlog.get_logger("notify")

DEFAULT_PREFS: dict[str, bool] = {
    "email": True,  # channel switches
    "sms": False,
    "daily": True,  # daily digest
    "weekly": True,  # weekly summary
    "returns": True,  # return-window reminders (7, 2, 1 days and the last day)
    "prices": True,  # price drops, price matches, target prices
    "payments": True,  # incoming-payment checks and overdue notices
    "plans": True,  # renewals and upcoming events
}
PREF_FOR_KIND = {
    "return_due": "returns",
    "price_drop": "prices",
    "price_match": "prices",
    "target_price": "prices",
    "tracking_paused": "prices",
    "renewal_due": "plans",
    "event_soon": "plans",
    "payment_check": "payments",
    "payment_overdue": "payments",
    "daily_digest": "daily",
    "weekly_digest": "weekly",
}
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


# ---------------------------------------------------------------------------- prefs


def prefs(user_doc: dict) -> dict[str, bool]:
    return {**DEFAULT_PREFS, **(user_doc.get("notify") or {})}


async def save_prefs(ctx: Ctx, user_id: str, data: dict[str, Any]) -> dict[str, bool]:
    def on(key: str) -> bool:
        v = data.get(key)
        return v is True or str(v).lower() in ("true", "on", "1", "yes")

    new = {k: on(k) for k in DEFAULT_PREFS}
    await ctx.db[USERS].update_one(
        {"user_id": user_id}, {"$set": {"notify": new, "updated_at": utcnow()}}
    )
    return new


def e164(phone: str | None, default_country: str = "1") -> str | None:
    """'(512) 555-0142' -> '+15125550142'. Returns None when it can't be a phone number."""
    if not phone:
        return None
    raw = phone.strip()
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+") and 8 <= len(digits) <= 15:
        return "+" + digits
    if len(digits) == 10:
        return f"+{default_country}{digits}"
    if len(digits) == 11 and digits.startswith(default_country):
        return "+" + digits
    return None


# --------------------------------------------------------------------------- senders


def _send_smtp(settings, to: str, subject: str, text: str, html: str | None) -> str:
    msg = EmailMessage()
    msg["From"] = settings.smtp_from
    msg["To"] = to
    msg["Subject"] = subject
    msg["Reply-To"] = settings.smtp_from
    msg["Message-ID"] = make_msgid(domain="homeledger")
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    password = settings.smtp_password.get_secret_value()
    if settings.smtp_ssl:
        server: smtplib.SMTP = smtplib.SMTP_SSL(
            settings.smtp_host, settings.smtp_port, timeout=20, context=ssl.create_default_context()
        )
    else:
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20)
    with server:
        if settings.smtp_starttls and not settings.smtp_ssl:
            server.starttls(context=ssl.create_default_context())
        if settings.smtp_user:
            server.login(settings.smtp_user, password)
        server.send_message(msg)
    return str(msg["Message-ID"])


async def _send_sms(settings, to: str, body: str) -> str:
    import httpx

    sid = settings.twilio_account_sid
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
            data={"To": to, "From": settings.twilio_from, "Body": body[:1500]},
            auth=(sid, settings.twilio_auth_token.get_secret_value()),
        )
    if resp.status_code >= 300:
        raise RuntimeError(f"Twilio HTTP {resp.status_code}: {resp.text[:200]}")
    return str(resp.json().get("sid", ""))


def email_configured(settings) -> bool:
    return bool(settings.smtp_host)


def sms_configured(settings) -> bool:
    return bool(
        settings.twilio_account_sid
        and settings.twilio_auth_token.get_secret_value()
        and settings.twilio_from
    )


# ---------------------------------------------------------------------------- outbox


async def send(
    ctx: Ctx,
    user_doc: dict,
    *,
    kind: str,
    dedupe_key: str,
    subject: str,
    text: str,
    html: str | None = None,
    sms_text: str | None = None,
    sms: bool = False,
    ref: dict[str, Any] | None = None,
    config: AppConfig | None = None,
    force: bool = False,
    email: bool | None = None,
) -> list[dict]:
    """Queue and deliver one notification. Idempotent per (user, channel, dedupe_key).

    email: None = follow the user's email switch; True/False = this message's own setting
    sms:   send a text too, if the user's SMS switch is on (or `email` is explicit, as for
           a payment row with its own Email/SMS boxes)."""
    config = config or await get_config(ctx.db)
    p = prefs(user_doc)
    category = PREF_FOR_KIND.get(kind)
    if not force and category and not p.get(category, True):
        return []
    out: list[dict] = []
    channels: list[tuple[str, str | None, str]] = []
    want_email = p["email"] if email is None else email
    want_sms = sms and (p["sms"] or email is not None)
    if (force or want_email) and config.flags.email_alerts:
        channels.append(("email", (user_doc.get("auth") or {}).get("email"), text))
    if sms_text and (force or want_sms) and config.flags.sms_alerts:
        channels.append(("sms", e164(user_doc.get("phone")), sms_text))
    for channel, to, body in channels:
        if not to:
            continue
        doc = {
            "_id": ObjectId(),
            "user_id": user_doc["user_id"],
            "channel": channel,
            "kind": kind,
            "dedupe_key": dedupe_key,
            "to": to,
            "subject": subject if channel == "email" else None,
            "body": body,
            "html": html if channel == "email" else None,
            "ref": ref or {},
            "status": "queued",
            "attempts": 0,
            "created_at": utcnow(),
            "updated_at": utcnow(),
        }
        if await ctx.db[NOTIFICATIONS].find_one(
            {"user_id": doc["user_id"], "channel": channel, "dedupe_key": dedupe_key}, {"_id": 1}
        ):
            continue
        try:
            await ctx.db[NOTIFICATIONS].insert_one(doc)
        except DuplicateKeyError:
            continue
        out.append(await deliver(ctx, doc))
    return out


async def deliver(ctx: Ctx, doc: dict) -> dict:
    s = ctx.settings
    status, provider_id, error = "logged", None, None
    try:
        if doc["channel"] == "email" and email_configured(s):
            provider_id = await asyncio.to_thread(
                _send_smtp, s, doc["to"], doc["subject"] or "", doc["body"], doc.get("html")
            )
            status = "sent"
        elif doc["channel"] == "sms" and sms_configured(s):
            provider_id = await _send_sms(s, doc["to"], doc["body"])
            status = "sent"
    except Exception as exc:  # noqa: BLE001 - a failed send is recorded and retried
        status, error = "failed", f"{type(exc).__name__}: {exc}"[:300]
        log.warning("send_failed", channel=doc["channel"], error=error)
    update = {
        "status": status,
        "provider_id": provider_id,
        "error": error,
        "attempts": doc.get("attempts", 0) + 1,
        "updated_at": utcnow(),
    }
    if status in ("sent", "logged"):
        update["sent_at"] = utcnow()
    await ctx.db[NOTIFICATIONS].update_one({"_id": doc["_id"]}, {"$set": update})
    doc.update(update)
    if status == "logged":
        log.info("notification_logged", channel=doc["channel"], kind=doc["kind"], to=doc["to"])
    return doc


async def retry_failed(ctx: Ctx, max_attempts: int = 5) -> int:
    since = utcnow() - timedelta(days=2)
    n = 0
    cursor = ctx.db[NOTIFICATIONS].find(
        {"status": "failed", "attempts": {"$lt": max_attempts}, "created_at": {"$gte": since}}
    )
    async for doc in cursor:
        await deliver(ctx, doc)
        n += 1
    return n


async def outbox(
    ctx: Ctx, user_id: str | None = None, limit: int = 100, kind: str | None = None
) -> list[dict]:
    query: dict[str, Any] = {}
    if user_id:
        query["user_id"] = user_id
    if kind:
        query["kind"] = kind
    docs = await ctx.db[NOTIFICATIONS].find(query).sort("created_at", -1).to_list(length=limit)
    out = []
    for d in docs:
        d = from_mongo(d)
        d["id"] = d.pop("_id")
        out.append(d)
    return out


# ------------------------------------------------------------------------- rendering


def render_email(template: str, **data: Any) -> str:
    from app.web.templating import templates

    data.setdefault("base_url", _base())
    return templates.env.get_template(f"email/{template}").render(**data)


def _base() -> str:
    from app.core.config import get_settings

    return get_settings().public_base_url.rstrip("/")


def money(v: Any) -> str:
    return f"${Decimal(str(v)):,.2f}" if v is not None else "—"


# --------------------------------------------------------------------- active users


async def active_users(ctx: Ctx, config: AppConfig) -> list[dict]:
    cutoff = utcnow() - timedelta(days=config.notifications.active_user_days)
    return (
        await ctx.db[USERS]
        .find({"disabled": {"$ne": True}, "last_login_at": {"$gte": cutoff}})
        .to_list(length=None)
    )


# ------------------------------------------------------------------- alert delivery

ALERT_SUBJECT = {
    "return_due": "Return reminder",
    "price_match": "Cheaper elsewhere",
    "price_drop": "Price drop",
    "target_price": "Target price reached",
    "renewal_due": "Renewal coming up",
    "event_soon": "Event coming up",
    "tracking_paused": "Price tracking paused",
    "payment_overdue": "Payment overdue",
}


def _sms_kind(alert: dict) -> str:
    if alert["kind"] == "return_due" and re.search(
        r"\b(today|tomorrow|last day)\b", alert["title"], re.I
    ):
        return "return_due_last"
    return alert["kind"]


async def deliver_alerts(ctx: Ctx) -> int:
    """Email (and SMS for urgent kinds) each new alert to its active owner, once."""
    config = await get_config(ctx.db)
    rows = await ctx.pg.all(
        """SELECT * FROM alerts WHERE notified_at IS NULL AND status='open'
           AND created_at > now() - interval '2 days' ORDER BY created_at LIMIT 500"""
    )
    if not rows:
        return 0
    users = {u["user_id"]: u for u in await active_users(ctx, config)}
    sent = 0
    for a in rows:
        user = users.get(a["user_id"])
        if user and a["kind"] in ALERT_SUBJECT:
            with use_timezone(user_timezone(user)):
                sent += await _send_alert(ctx, user, a, config)
        await ctx.pg.execute("UPDATE alerts SET notified_at=now() WHERE id=:i", i=a["id"])
    return sent


async def _send_alert(ctx: Ctx, user: dict, a: dict, config: AppConfig) -> int:
    link = a.get("link") or "/alerts"
    url = link if link.startswith("http") else f"{_base()}{link}"
    text = f"{a['title']}\n\n{a.get('body') or ''}\n\nOpen: {url}\n"
    html = render_email("alert.html", alert=a, url=url, title=a["title"])
    result = await send(
        ctx,
        user,
        kind=a["kind"],
        dedupe_key=f"alert:{a['id']}",
        subject=f"{ALERT_SUBJECT[a['kind']]}: {a['title']}"[:150],
        text=text,
        html=html,
        sms=_sms_kind(a) in config.notifications.sms_kinds,
        sms_text=f"HomeLedger: {a['title']}. {url}",
        ref={"alert_id": str(a["id"])},
        config=config,
    )
    return len(result)


# ------------------------------------------------------------------------- digests


async def digest_data(ctx: Ctx, user: dict, config: AppConfig, days: int) -> dict[str, Any]:
    from app.services import incoming, market
    from app.services.purchases import open_returns

    uid = user["user_id"]
    returns = await open_returns(ctx.db, ctx.pg, uid, within_days=366)
    best = await market.best_by_purchase(ctx, [p["id"] for p in returns])
    for p in returns:
        p["best_offer"] = best.get(p["id"])
    since = utcnow() - timedelta(days=days)
    new_alerts = await ctx.pg.all(
        """SELECT * FROM alerts WHERE user_id=:u AND status='open' AND created_at >= :s
           AND kind IN ('price_match','price_drop','target_price','renewal_due','event_soon')
           ORDER BY created_at DESC LIMIT 20""",
        u=uid,
        s=since,
    )
    data: dict[str, Any] = {
        "user": user,
        "returns_closing": [p for p in returns if p["days_left"] <= 7],
        "returns_count": len(returns),
        "returns_value": sum((p["paid"] for p in returns), Decimal("0.00")),
        "cheaper": [p for p in returns if p.get("best_offer")],
        "similar": await market.similar_cheaper(ctx, uid, config),
        "alerts": new_alerts,
        "payments": await incoming.attention(ctx, uid),
        "today": today(),
        "money": money,
    }
    if days >= 7:
        start = today() - timedelta(days=7)
        data["spend_total"] = (
            await ctx.pg.one(
                "SELECT COALESCE(SUM(amount),0) AS t FROM spend_ledger "
                "WHERE user_id=:u AND txn_date > CAST(:d AS date)",
                u=uid,
                d=start,
            )
        )["t"]
        data["spend_by_category"] = await ctx.pg.all(
            """SELECT category, SUM(amount) AS total FROM spend_ledger
               WHERE user_id=:u AND txn_date > CAST(:d AS date)
               GROUP BY category ORDER BY total DESC LIMIT 6""",
            u=uid,
            d=start,
        )
        data["payments_next"] = await incoming.expected_between(
            ctx, uid, today(), today() + timedelta(days=7)
        )
        data["received_week"] = await ctx.pg.all(
            """SELECT c.*, p.payer, p.kind FROM incoming_cycles c
               JOIN incoming_payments p ON p.id = c.payment_id
               WHERE c.user_id=:u AND c.status='received' AND c.received_on > CAST(:d AS date)
               ORDER BY c.received_on DESC""",
            u=uid,
            d=start,
        )
    return data


def _has_news(d: dict) -> bool:
    return bool(
        d["returns_closing"]
        or d["cheaper"]
        or d["similar"]
        or d["alerts"]
        or d["payments"]["overdue"]
        or d["payments"]["awaiting"]
    )


async def send_digest(
    ctx: Ctx, user: dict, config: AppConfig, weekly: bool, now: datetime | None = None
) -> list[dict]:
    d = await digest_data(ctx, user, config, 7 if weekly else 1)
    if not weekly and not _has_news(d):
        return []
    now = now or local_now()
    if weekly:
        y, w, _ = now.isocalendar()
        key, kind = f"weekly:{y}-W{w:02d}", "weekly_digest"
        subject = f"Your week: {money(d['spend_total'])} spent, {d['returns_count']} returnable"
    else:
        key, kind = f"daily:{now.date().isoformat()}", "daily_digest"
        bits = []
        if d["returns_closing"]:
            bits.append(f"{len(d['returns_closing'])} return window(s) closing")
        if d["cheaper"]:
            bits.append(f"{len(d['cheaper'])} cheaper elsewhere")
        if d["payments"]["overdue"]:
            bits.append(f"{len(d['payments']['overdue'])} payment(s) overdue")
        subject = "Today: " + (", ".join(bits) if bits else "your HomeLedger update")
    template = "weekly.html" if weekly else "daily.html"
    html = render_email(template, title=subject, **d)
    text = render_email(template.replace(".html", ".txt"), **d)
    return await send(
        ctx, user, kind=kind, dedupe_key=key, subject=subject, text=text, html=html, config=config
    )


async def digests(ctx: Ctx, now: datetime | None = None) -> int:
    """Hourly: each active user gets the daily digest at `digest_hour` in their own time
    zone, and the weekly summary on `weekly_day`. `now` (tests): a UTC instant, or a
    naive wall-clock time applied to every user."""
    config = await get_config(ctx.db)
    n = config.notifications
    sent = 0
    for user in await active_users(ctx, config):
        with use_timezone(user_timezone(user)):
            if now is None:
                local = local_now()
            elif now.tzinfo is None:
                local = now.replace(tzinfo=local_tz())
            else:
                local = now.astimezone(local_tz())
            if local.hour != n.digest_hour:
                continue
            p = prefs(user)
            try:
                if p["daily"]:
                    sent += len(await send_digest(ctx, user, config, weekly=False, now=local))
                if WEEKDAYS[local.weekday()] == n.weekly_day and p["weekly"]:
                    sent += len(await send_digest(ctx, user, config, weekly=True, now=local))
            except Exception:  # noqa: BLE001 - one user's data must not stop the others
                log.exception("digest_failed", user_id=user.get("user_id"))
    return sent


def days_word(d: Any) -> str:
    n = (as_date(d) - today()).days if d else None
    if n is None:
        return ""
    return "today" if n == 0 else ("tomorrow" if n == 1 else f"in {n} days")
