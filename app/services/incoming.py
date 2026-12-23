"""Recurring incoming payments: rent, interest, fees, commission, referrals ...

Postgres tables: `incoming_payments` (the schedule) and `incoming_cycles` (one row per
expected date). The life of a cycle:

  pending ──(due date, prompt by email/SMS: "Did you receive it?")──┐
     │  YES (link, email reply, SMS reply, web)  -> received  (last_received_date updated)
     │  NO                                         -> not_received (keep asking daily)
     └─ no YES within `payment_followup_days` (default 7) after the due date -> overdue
        overdue = shown as "Due" in red on the dashboard and the payments page, plus an
        alert, until someone confirms it.
"""

import re
import secrets
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import jwt
import structlog

from app.core.context import Ctx
from app.core.errors import NotFound, ValidationFailed
from app.core.util import as_date, local_now, money, today, use_timezone, user_timezone, utcnow
from app.db.mongo import USERS
from app.services import alerts, notify
from app.services.app_config import get_config
from app.services.plans import _uuid

log = structlog.get_logger("incoming")

KINDS = ["rent", "interest", "fee", "commission", "referral", "other"]
FREQUENCIES = {"monthly": 1, "quarterly": 3, "yearly": 12}
OPEN = ("pending", "not_received", "overdue")
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I
TOKEN_TYPE = "incoming-confirm"  # noqa: S105 - JWT "typ" claim, not a secret
YES_WORDS = {"yes", "y", "received", "got", "recd", "rcvd", "paid", "done", "ok"}
NO_WORDS = {"no", "n", "not", "nope", "missing", "pending"}


# ------------------------------------------------------------------- schedule maths


def _on(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, monthrange(year, month)[1]))


def _add_months(year: int, month: int, n: int) -> tuple[int, int]:
    m = month - 1 + n
    return year + m // 12, m % 12 + 1


def due_dates(p: dict, start: date, end: date) -> list[date]:
    """Expected dates of payment p within [start, end] (inclusive)."""
    step = FREQUENCIES[p["frequency"]]
    first_ok = as_date(p["start_date"])
    last_ok = as_date(p.get("until_date")) or date.max
    y, m = first_ok.year, first_ok.month
    if _on(y, m, p["expected_day"]) < first_ok:
        y, m = _add_months(y, m, step)
    out: list[date] = []
    while True:
        d = _on(y, m, p["expected_day"])
        if d > end or d > last_ok:
            break
        if d >= start:
            out.append(d)
        y, m = _add_months(y, m, step)
        if len(out) > 400:
            break
    return out


def latest_due(p: dict, on: date) -> date | None:
    span = 366 * (FREQUENCIES[p["frequency"]] // 12 + 1)
    dates = due_dates(p, on - timedelta(days=span), on)
    return dates[-1] if dates else None


def next_due(p: dict, after: date) -> date | None:
    dates = due_dates(p, after, after + timedelta(days=400))
    return dates[0] if dates else None


# ------------------------------------------------------------------------ validation


def clean(data: dict[str, Any]) -> dict[str, Any]:
    errors = []
    kind = (data.get("kind") or "other").lower()
    if kind not in KINDS:
        errors.append({"loc": ["kind"], "msg": f"One of {', '.join(KINDS)}"})
    payer = str(data.get("payer") or "").strip()
    if not payer:
        errors.append({"loc": ["payer"], "msg": "Who pays you? (From)"})
    amount = money(data.get("amount"), None)
    if amount is None or amount <= 0:
        errors.append({"loc": ["amount"], "msg": "Amount must be more than 0"})
    freq = (data.get("frequency") or "monthly").lower()
    if freq not in FREQUENCIES:
        errors.append({"loc": ["frequency"], "msg": "monthly, quarterly or yearly"})
    try:
        day = int(data.get("expected_day") or 0)
    except (TypeError, ValueError):
        day = 0
    if not 1 <= day <= 31:
        errors.append({"loc": ["expected_day"], "msg": "Day of the month, 1-31"})
    start = as_date(data.get("start_date")) or today()
    until = as_date(data.get("until_date"))
    if until and until < start:
        errors.append({"loc": ["until_date"], "msg": "Until date is before the start date"})
    if errors:
        raise ValidationFailed("Check the highlighted fields", errors)

    def flag(key: str, default: bool) -> bool:
        v = data.get(key)
        if v is None:
            return default
        if isinstance(v, list):
            v = v[-1]
        return v is True or str(v).lower() in ("true", "on", "1", "yes")

    return {
        "kind": kind,
        "payer": payer[:120],
        "amount": amount,
        "frequency": freq,
        "expected_day": day,
        "start_date": start,
        "until_date": until,
        "last_received_date": as_date(data.get("last_received_date")),
        "alert_email": flag("alert_email", True),
        "alert_sms": flag("alert_sms", False),
        "notes": (str(data.get("notes") or "").strip() or None),
    }


# ------------------------------------------------------------------------------ CRUD

COLS = (
    "kind, payer, amount, frequency, expected_day, start_date, until_date, "
    "last_received_date, alert_email, alert_sms, notes"
)


async def create(ctx: Ctx, user_id: str, data: dict) -> dict:
    v = clean(data)
    row = await ctx.pg.one(
        f"""INSERT INTO incoming_payments (user_id, {COLS})
            VALUES (:u, :kind, :payer, :amount, :frequency, :expected_day, :start_date,
                    :until_date, :last_received_date, :alert_email, :alert_sms, :notes)
            RETURNING *""",  # noqa: S608 - column list is a constant
        u=user_id,
        **v,
    )
    await refresh(ctx, user_id)
    return await get(ctx, user_id, str(row["id"]))


async def update(ctx: Ctx, user_id: str, payment_id: str, data: dict) -> dict:
    current = await _raw(ctx, user_id, payment_id)
    merged = {**current, **{k: v for k, v in data.items() if v is not None}}
    for key in ("until_date", "last_received_date", "notes"):
        if key in data and data[key] in ("", None):
            merged[key] = None
    v = clean(merged)
    sets = ", ".join(f"{k}=:{k}" for k in v)
    await ctx.pg.execute(
        f"UPDATE incoming_payments SET {sets} WHERE id=:i AND user_id=:u",  # noqa: S608
        i=current["id"],
        u=user_id,
        **v,
    )
    # A changed schedule re-bases open cycles that no longer match an expected date
    await ctx.pg.execute(
        """DELETE FROM incoming_cycles WHERE payment_id=:i AND status IN ('pending','overdue')
           AND prompts_sent = 0""",
        i=current["id"],
    )
    await refresh(ctx, user_id)
    return await get(ctx, user_id, payment_id)


async def delete(ctx: Ctx, user_id: str, payment_id: str) -> None:
    current = await _raw(ctx, user_id, payment_id)
    await ctx.pg.execute(
        "DELETE FROM incoming_payments WHERE id=:i AND user_id=:u", i=current["id"], u=user_id
    )
    await ctx.pg.execute(
        "UPDATE alerts SET status='done' WHERE user_id=:u AND ref_id LIKE :r",
        u=user_id,
        r=f"{payment_id}%",
    )


async def _raw(ctx: Ctx, user_id: str, payment_id: str) -> dict:
    row = await ctx.pg.one(
        "SELECT * FROM incoming_payments WHERE id=:i AND user_id=:u",
        i=_uuid(payment_id),
        u=user_id,
    )
    if not row:
        raise NotFound("Payment not found")
    return dict(row)


async def get(ctx: Ctx, user_id: str, payment_id: str) -> dict:
    rows = await list_payments(ctx, user_id, only=payment_id)
    if not rows:
        raise NotFound("Payment not found")
    return rows[0]


STATUS_LABEL = {
    "upcoming": "Upcoming",
    "due_today": "Due today",
    "pending": "Awaiting confirmation",
    "not_received": "Not received yet",
    "overdue": "Due",
    "received": "Received",
    "ended": "Ended",
}


async def list_payments(ctx: Ctx, user_id: str, only: str | None = None) -> list[dict]:
    rows = await ctx.pg.all(
        """SELECT p.*, c.id AS cycle_id, c.due_date AS cycle_due, c.status AS cycle_status,
                  c.received_on, c.reply_code, c.prompts_sent
           FROM incoming_payments p
           LEFT JOIN LATERAL (SELECT * FROM incoming_cycles c WHERE c.payment_id = p.id
                              ORDER BY due_date DESC LIMIT 1) c ON true
           WHERE p.user_id=:u AND (CAST(:only AS uuid) IS NULL OR p.id = CAST(:only AS uuid))
           ORDER BY p.active DESC, p.expected_day, p.payer""",
        u=user_id,
        only=_uuid(only) if only else None,
    )
    t = today()
    out = []
    for r in rows:
        p = dict(r)
        p["id"] = str(p["id"])
        p["next_due"] = next_due(p, t + timedelta(days=1))
        if p.get("until_date") and p["until_date"] < t and p["cycle_status"] in (None, "received"):
            state = "ended"
        elif p["cycle_status"] in OPEN:
            state = p["cycle_status"]
            if state == "pending" and p["cycle_due"] == t:
                state = "due_today"
        elif p["cycle_status"] == "received" and p["cycle_due"] and p["received_on"]:
            state = "received"
        else:
            state = "upcoming"
        p["state"] = state
        p["state_label"] = STATUS_LABEL[state]
        p["days_late"] = (t - p["cycle_due"]).days if p.get("cycle_due") else None
        out.append(p)
    return out


async def cycles(ctx: Ctx, user_id: str, payment_id: str, limit: int = 24) -> list[dict]:
    p = await _raw(ctx, user_id, payment_id)
    return await ctx.pg.all(
        "SELECT * FROM incoming_cycles WHERE payment_id=:i ORDER BY due_date DESC LIMIT :l",
        i=p["id"],
        l=limit,
    )


# --------------------------------------------------------------------- cycle engine


async def _new_code(ctx: Ctx) -> str:
    for _ in range(10):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        if not await ctx.pg.one("SELECT 1 FROM incoming_cycles WHERE reply_code=:c", c=code):
            return code
    raise RuntimeError("could not allocate a reply code")


async def ensure_cycle(ctx: Ctx, p: dict, on: date) -> dict | None:
    """Create the cycle for the latest expected date on or before `on` (idempotent)."""
    due = latest_due(p, on)
    if due is None:
        return None
    received = p.get("last_received_date")
    # Already marked received around that date (or later) -> nothing to ask
    auto = received is not None and received >= due - timedelta(days=5)
    await ctx.pg.execute(
        """INSERT INTO incoming_cycles (payment_id, user_id, due_date, amount, status,
               received_on, confirmed_via, reply_code)
           VALUES (:p, :u, :d, :a, :s, :r, :via, :code)
           ON CONFLICT (payment_id, due_date) DO NOTHING""",
        p=p["id"],
        u=p["user_id"],
        d=due,
        a=p["amount"],
        s="received" if auto else "pending",
        r=received if auto else None,
        via="auto" if auto else None,
        code=await _new_code(ctx),
    )
    return await ctx.pg.one(
        "SELECT * FROM incoming_cycles WHERE payment_id=:p AND due_date=:d", p=p["id"], d=due
    )


async def _mark_overdue(ctx: Ctx, user_id: str | None, followup_days: int) -> list[dict]:
    rows = await ctx.pg.all(
        """UPDATE incoming_cycles SET status='overdue'
           WHERE status IN ('pending','not_received')
             AND due_date < CAST(:cut AS date)
             AND (CAST(:u AS text) IS NULL OR user_id = CAST(:u AS text))
           RETURNING *""",
        cut=today() - timedelta(days=followup_days),
        u=user_id,
    )
    for c in rows:
        p = await ctx.pg.one("SELECT * FROM incoming_payments WHERE id=:i", i=c["payment_id"])
        if not p:
            continue
        await alerts.raise_alert(
            ctx,
            c["user_id"],
            "payment_overdue",
            f"{p['id']}:{c['due_date']}",
            f"{p['kind'].capitalize()} from {p['payer']} is overdue",
            f"{_m(c['amount'])} was expected on {c['due_date']:%b %-d} and hasn't been "
            "confirmed. Mark it received when it arrives.",
            None,
            "/payments",
        )
    return rows


async def refresh(ctx: Ctx, user_id: str) -> None:
    """Bring one user's cycles up to date (called when the page loads; no messages)."""
    config = await get_config(ctx.db)
    for p in await ctx.pg.all(
        "SELECT * FROM incoming_payments WHERE user_id=:u AND active", u=user_id
    ):
        await ensure_cycle(ctx, dict(p), today())
    await _mark_overdue(ctx, user_id, config.notifications.payment_followup_days)


async def process(ctx: Ctx) -> dict[str, int]:
    """Hourly job, per user in their own time zone: create cycles, send "did you receive
    it?" checks once a day from the due date (from `payment_prompt_hour` local time) for
    `payment_followup_days`, then mark unconfirmed cycles overdue."""
    config = await get_config(ctx.db)
    stats = {"cycles": 0, "prompts": 0, "overdue": 0}
    owners = await ctx.pg.all("SELECT DISTINCT user_id FROM incoming_payments WHERE active")
    for row in owners:
        user = await ctx.db[USERS].find_one({"user_id": row["user_id"]})
        with use_timezone(user_timezone(user)):
            await _process_user(ctx, row["user_id"], user, config, stats)
    return stats


async def _process_user(ctx: Ctx, user_id: str, user: dict | None, config, stats) -> None:
    n = config.notifications
    t = today()
    for p in await ctx.pg.all(
        "SELECT * FROM incoming_payments WHERE active AND user_id=:u", u=user_id
    ):
        if await ensure_cycle(ctx, dict(p), t):
            stats["cycles"] += 1
    stats["overdue"] += len(await _mark_overdue(ctx, user_id, n.payment_followup_days))
    if not user or user.get("disabled") or local_now().hour < n.payment_prompt_hour:
        return
    due = await ctx.pg.all(
        """SELECT c.*, p.kind, p.payer, p.alert_email, p.alert_sms, p.frequency
           FROM incoming_cycles c JOIN incoming_payments p ON p.id = c.payment_id
           WHERE p.active AND c.user_id=:u AND c.status IN ('pending','not_received')
             AND c.due_date <= CAST(:t AS date)
             AND (c.last_prompt_on IS NULL OR c.last_prompt_on < CAST(:t AS date))
             AND (p.alert_email OR p.alert_sms)""",
        u=user_id,
        t=t,
    )
    for c in due:
        await send_prompt(ctx, user, dict(c))
        await ctx.pg.execute(
            """UPDATE incoming_cycles SET prompts_sent = prompts_sent + 1,
                   last_prompt_on = CAST(:t AS date) WHERE id=:i""",
            t=t,
            i=c["id"],
        )
        stats["prompts"] += 1


def _m(v: Any) -> str:
    return f"${Decimal(str(v)):,.2f}"


async def send_prompt(ctx: Ctx, user: dict, c: dict) -> list[dict]:
    s = ctx.settings
    base = s.public_base_url.rstrip("/")
    yes = f"{base}/r/pay/{token(s, c, 'yes')}"
    no = f"{base}/r/pay/{token(s, c, 'no')}"
    first = (c.get("prompts_sent") or 0) == 0
    what = f"{_m(c['amount'])} {c['kind']} from {c['payer']}"
    late = (today() - c["due_date"]).days
    subject = (
        f"Did you receive {what}? [HL-{c['reply_code']}]"
        if first
        else f"Reminder: has {what} arrived? ({late} day{'s' if late != 1 else ''} late) "
        f"[HL-{c['reply_code']}]"
    )
    text = (
        f"{what} was expected on {c['due_date']:%a %b %-d}.\n\n"
        f"Received it?  {yes}\nNot yet?      {no}\n\n"
        f"Or reply to this email with YES or NO (and optionally the date received).\n"
        f"Reference: {c['reply_code']}\n"
    )
    html = notify.render_email(
        "payment_check.html", c=c, what=what, yes=yes, no=no, first=first, late=late,
        title=subject,
    )  # fmt: skip
    sms = (
        f"HomeLedger: did you receive {what} (due {c['due_date']:%b %-d})? "
        f"Reply YES {c['reply_code']} or NO {c['reply_code']}."
    )
    return await notify.send(
        ctx,
        user,
        kind="payment_check",
        dedupe_key=f"pay:{c['id']}:{today().isoformat()}",
        subject=subject,
        text=text,
        html=html,
        sms_text=sms,
        sms=bool(c.get("alert_sms")),
        email=bool(c.get("alert_email")),
        ref={"cycle_id": str(c["id"]), "reply_code": c["reply_code"]},
    )


# ---------------------------------------------------------------------- confirming


async def confirm(
    ctx: Ctx,
    user_id: str,
    cycle_id: str,
    received: bool,
    via: str = "web",
    on: date | None = None,
    amount: Decimal | None = None,
) -> dict:
    c = await ctx.pg.one(
        "SELECT * FROM incoming_cycles WHERE id=:i AND user_id=:u", i=_uuid(cycle_id), u=user_id
    )
    if not c:
        raise NotFound("Payment check not found")
    if received:
        on = on or today()
        row = await ctx.pg.one(
            """UPDATE incoming_cycles SET status='received', received_on=:d,
                   received_amount=:a, confirmed_via=:v WHERE id=:i RETURNING *""",
            d=on,
            a=amount or c["amount"],
            v=via,
            i=c["id"],
        )
        await ctx.pg.execute(
            """UPDATE incoming_payments SET last_received_date =
                   GREATEST(COALESCE(last_received_date, CAST(:d AS date)), CAST(:d AS date))
               WHERE id=:p""",
            d=on,
            p=c["payment_id"],
        )
        await ctx.pg.execute(
            "UPDATE alerts SET status='done' WHERE user_id=:u AND ref_id=:r",
            u=user_id,
            r=f"{c['payment_id']}:{c['due_date']}",
        )
    else:
        new = "overdue" if c["status"] == "overdue" else "not_received"
        row = await ctx.pg.one(
            "UPDATE incoming_cycles SET status=:s, confirmed_via=:v WHERE id=:i RETURNING *",
            s=new,
            v=via,
            i=c["id"],
        )
    log.info("payment_confirmed", cycle=str(c["id"]), received=received, via=via)
    return dict(row)


async def mark_received(ctx: Ctx, user_id: str, payment_id: str, on: date | None = None) -> dict:
    """'Received' button on a row: confirm the open cycle, or the latest one."""
    p = await _raw(ctx, user_id, payment_id)
    c = await ensure_cycle(ctx, p, today())
    if c is None:  # nothing expected yet: just record the date
        await ctx.pg.execute(
            "UPDATE incoming_payments SET last_received_date=:d WHERE id=:i",
            d=on or today(),
            i=p["id"],
        )
        return {}
    return await confirm(ctx, user_id, str(c["id"]), True, "web", on)


async def attention(ctx: Ctx, user_id: str) -> dict[str, list[dict]]:
    rows = await ctx.pg.all(
        """SELECT c.*, p.kind, p.payer FROM incoming_cycles c
           JOIN incoming_payments p ON p.id = c.payment_id
           WHERE c.user_id=:u AND p.active AND c.status IN ('pending','not_received','overdue')
             AND c.due_date <= CAST(:t AS date)
           ORDER BY c.due_date""",
        u=user_id,
        t=today(),
    )
    return {
        "overdue": [r for r in rows if r["status"] == "overdue"],
        "awaiting": [r for r in rows if r["status"] != "overdue"],
    }


async def expected_between(ctx: Ctx, user_id: str, start: date, end: date) -> list[dict]:
    out = []
    for p in await ctx.pg.all(
        "SELECT * FROM incoming_payments WHERE user_id=:u AND active", u=user_id
    ):
        for d in due_dates(dict(p), start, end):
            out.append(
                {"due_date": d, "payer": p["payer"], "kind": p["kind"], "amount": p["amount"]}
            )
    return sorted(out, key=lambda x: x["due_date"])


async def summary(ctx: Ctx, user_id: str) -> dict[str, Any]:
    t = today()
    month_start = t.replace(day=1)
    month_end = _on(t.year, t.month, 31)
    expected = await expected_between(ctx, user_id, month_start, month_end)
    received = await ctx.pg.one(
        """SELECT COALESCE(SUM(COALESCE(received_amount, amount)), 0) AS total
           FROM incoming_cycles WHERE user_id=:u AND status='received'
             AND due_date BETWEEN CAST(:a AS date) AND CAST(:b AS date)""",
        u=user_id,
        a=month_start,
        b=month_end,
    )
    att = await attention(ctx, user_id)
    return {
        "expected_month": sum((e["amount"] for e in expected), Decimal("0.00")),
        "received_month": received["total"] if received else Decimal("0.00"),
        "overdue": att["overdue"],
        "awaiting": att["awaiting"],
        "overdue_total": sum((c["amount"] for c in att["overdue"]), Decimal("0.00")),
    }


# ---------------------------------------------------------- links, email & SMS replies


def token(settings, c: dict, action: str) -> str:
    return jwt.encode(
        {
            "typ": TOKEN_TYPE,
            "sub": str(c["id"]),
            "uid": c["user_id"],
            "act": action,
            "exp": utcnow() + timedelta(days=45),
        },
        settings.secret_key.get_secret_value(),
        algorithm="HS256",
    )


def read_token(settings, raw: str) -> dict:
    try:
        claims = jwt.decode(raw, settings.secret_key.get_secret_value(), algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise NotFound("This link has expired or is not valid") from exc
    if claims.get("typ") != TOKEN_TYPE or claims.get("act") not in ("yes", "no"):
        raise NotFound("This link is not valid")
    return claims


async def cycle_detail(ctx: Ctx, cycle_id: str, user_id: str) -> dict | None:
    return await ctx.pg.one(
        """SELECT c.*, p.kind, p.payer FROM incoming_cycles c
           JOIN incoming_payments p ON p.id = c.payment_id
           WHERE c.id=:i AND c.user_id=:u""",
        i=_uuid(cycle_id),
        u=user_id,
    )


CODE_RE = re.compile(r"\b(?:HL-)?([A-HJ-NP-Z2-9]{6})\b")
DATE_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\b")


def parse_reply(text: str, subject: str = "") -> tuple[bool | None, str | None, date | None]:
    """'YES ABC234', 'no', 'Received 12/3' -> (received?, code, date). Quoted text ignored."""
    lines = [
        ln.strip()
        for ln in (text or "").splitlines()
        if ln.strip() and not ln.lstrip().startswith(">")
    ]
    first = lines[0] if lines else ""
    if re.match(r"^on .+ wrote:$", first, re.I):
        first = ""
    words = re.findall(r"[a-z]+", first.lower())
    answer: bool | None = None
    for w in words[:4]:
        if w in YES_WORDS:
            answer = True
            break
        if w in NO_WORDS:
            answer = False
            break
    code = None
    for source in (first.upper(), (subject or "").upper()):
        m = CODE_RE.search(source)
        if m and m.group(1) not in ("RECEIV",):
            code = m.group(1)
            break
    when = None
    m = DATE_RE.search(first)
    if m and answer:
        try:
            year = int(m[3]) if m[3] else today().year
            year = year + 2000 if year < 100 else year
            when = date(year, int(m[1]), int(m[2]))
            if when > today():
                when = None
        except ValueError:
            when = None
    return answer, code, when


async def handle_reply(
    ctx: Ctx, channel: str, sender: str, text: str, subject: str = ""
) -> tuple[bool, str]:
    """Apply an emailed or texted YES/NO. Only the payment's owner can answer, and the
    reply must name the reference code unless the sender has exactly one open check."""
    answer, code, when = parse_reply(text, subject)
    if answer is None:
        return False, "Reply YES or NO with the reference code, e.g. YES ABC234."
    if channel == "sms":
        user = await ctx.db[USERS].find_one({"phone_e164": notify.e164(sender)})
    else:
        email = (re.search(r"[\w.+-]+@[\w.-]+", sender or "") or [None])[0]
        user = await ctx.db[USERS].find_one({"auth.email": email.lower()}) if email else None
    if not user:
        return False, "We couldn't match this reply to an account."
    with use_timezone(user_timezone(user)):  # "received today" = their today
        return await _apply_reply(ctx, user["user_id"], answer, code, when, channel)


async def _apply_reply(
    ctx: Ctx, uid: str, answer: bool, code: str | None, when: date | None, channel: str
) -> tuple[bool, str]:
    if code:
        c = await ctx.pg.one(
            "SELECT * FROM incoming_cycles WHERE reply_code=:c AND user_id=:u", c=code, u=uid
        )
    else:
        open_rows = await ctx.pg.all(
            """SELECT * FROM incoming_cycles WHERE user_id=:u AND status IN
               ('pending','not_received','overdue') AND due_date <= CAST(:t AS date)""",
            u=uid,
            t=today(),
        )
        if len(open_rows) != 1:
            return False, (
                "You have several payments waiting; reply with the code, e.g. YES ABC234."
                if open_rows
                else "There is no payment waiting for confirmation."
            )
        c = open_rows[0]
    if not c:
        return False, "That reference code wasn't found."
    await confirm(ctx, uid, str(c["id"]), answer, channel, when)
    p = await ctx.pg.one("SELECT payer, kind FROM incoming_payments WHERE id=:i", i=c["payment_id"])
    what = f"{p['kind']} from {p['payer']}" if p else "the payment"
    return True, (
        f"Thanks, marked {what} as received."
        if answer
        else f"Noted, {what} not received yet. We'll check again tomorrow."
    )
