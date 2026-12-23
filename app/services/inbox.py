"""Read emailed YES/NO replies to payment checks from an IMAP mailbox (optional).

Configure IMAP_HOST / IMAP_USER / IMAP_PASSWORD for the mailbox that receives replies to
SMTP_FROM. Unread messages are parsed, applied (incoming.handle_reply) and marked read.
"""

import asyncio
import email
import imaplib
from email.header import decode_header, make_header
from email.message import Message

import structlog

from app.core.context import Ctx

log = structlog.get_logger("inbox")


def _text(msg: Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and not part.get_filename():
                payload = part.get_payload(decode=True) or b""
                return payload.decode(part.get_content_charset() or "utf-8", "replace")
        return ""
    payload = msg.get_payload(decode=True) or b""
    return payload.decode(msg.get_content_charset() or "utf-8", "replace")


def fetch_unread(settings, limit: int = 50) -> list[tuple[str, str, str]]:
    box = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port, timeout=30)
    out: list[tuple[str, str, str]] = []
    try:
        box.login(settings.imap_user, settings.imap_password.get_secret_value())
        box.select(settings.imap_folder)
        _, data = box.search(None, "UNSEEN")
        for num in (data[0].split() if data and data[0] else [])[:limit]:
            _, parts = box.fetch(num, "(RFC822)")
            raw = parts[0][1] if parts and isinstance(parts[0], tuple) else None
            if not raw:
                continue
            msg = email.message_from_bytes(raw)
            out.append(
                (
                    str(make_header(decode_header(msg.get("From", "")))),
                    str(make_header(decode_header(msg.get("Subject", "")))),
                    _text(msg),
                )
            )
            box.store(num, "+FLAGS", "\\Seen")
    finally:
        try:
            box.logout()
        except Exception:  # noqa: BLE001, S110 - best effort
            pass
    return out


async def poll(ctx: Ctx) -> int:
    from app.services import incoming

    s = ctx.settings
    if not (s.imap_host and s.imap_user):
        return 0
    try:
        messages = await asyncio.to_thread(fetch_unread, s)
    except (OSError, imaplib.IMAP4.error) as exc:
        log.warning("imap_failed", error=str(exc)[:200])
        return 0
    applied = 0
    for sender, subject, body in messages:
        ok, note = await incoming.handle_reply(ctx, "email", sender, body, subject)
        applied += int(ok)
        log.info("email_reply", ok=ok, note=note)
    return applied
