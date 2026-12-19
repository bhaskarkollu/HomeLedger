"""Receipt upload / link, background parsing, review and confirm into a purchase."""

from typing import Any
from urllib.parse import urlsplit

from bson import ObjectId

from app.core.context import Ctx
from app.core.errors import NotFound, ValidationFailed
from app.core.util import from_mongo, oid, utcnow
from app.db.mongo import RECEIPTS
from app.ingest.ocr import HTML_TYPES, IMAGE_TYPES, PDF_TYPES, TEXT_TYPES, extract_text
from app.ingest.receipt_parser import parse_receipt
from app.services import crawl, purchases
from app.services.app_config import get_config

ALLOWED_TYPES = IMAGE_TYPES | PDF_TYPES | HTML_TYPES | TEXT_TYPES
MAGIC = {
    b"\xff\xd8\xff": "image/jpeg",
    b"\x89PNG": "image/png",
    b"%PDF": "application/pdf",
    b"RIFF": "image/webp",
    b"II*\x00": "image/tiff",
    b"MM\x00*": "image/tiff",
}


def sniff(data: bytes, declared: str | None) -> str:
    for magic, ctype in MAGIC.items():
        if data.startswith(magic):
            return ctype
    if data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftyphevc"):
        return "image/heic"
    head = data[:512].lower()
    if b"<html" in head or b"<!doctype html" in head:
        return "text/html"
    if declared == "text/plain":
        return "text/plain"
    raise ValidationFailed("Unsupported file type: upload JPG, PNG, HEIC, WEBP, PDF or HTML")


async def upload(
    ctx: Ctx,
    user_id: str,
    data: bytes,
    filename: str,
    declared: str | None,
    member_id: str | None = None,
) -> dict:
    if not data:
        raise ValidationFailed("The file is empty")
    if len(data) > ctx.settings.max_upload_mb * 1024 * 1024:
        raise ValidationFailed(f"File is larger than {ctx.settings.max_upload_mb} MB")
    ctype = sniff(data, declared)
    safe_name = "".join(c for c in (filename or "receipt") if c.isalnum() or c in "._- ")[:80]
    file_id = await ctx.files.put(data, safe_name or "receipt", ctype, user_id)
    now = utcnow()
    doc = {
        "_id": ObjectId(),
        "user_id": user_id,
        "member_id": member_id or None,
        "source": "upload",
        "file_id": file_id,
        "filename": safe_name,
        "content_type": ctype,
        "status": "queued",
        "created_at": now,
        "updated_at": now,
    }
    await ctx.db[RECEIPTS].insert_one(doc)
    doc["job_id"] = await ctx.jobs.enqueue("ocr.parse_receipt", str(doc["_id"]))
    await ctx.db[RECEIPTS].update_one({"_id": doc["_id"]}, {"$set": {"job_id": doc["job_id"]}})
    return serialize(doc)


async def from_link(ctx: Ctx, user_id: str, url: str, member_id: str | None = None) -> dict:
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValidationFailed("Enter a full http(s) link")
    now = utcnow()
    doc = {
        "_id": ObjectId(),
        "user_id": user_id,
        "member_id": member_id or None,
        "source": "link",
        "url": url.strip(),
        "status": "fetching",
        "created_at": now,
        "updated_at": now,
    }
    await ctx.db[RECEIPTS].insert_one(doc)
    # The app never fetches the page itself: the crawler sandbox does (ADR-010).
    await crawl.enqueue_receipt_link(ctx, str(doc["_id"]), doc["url"])
    return serialize(doc)


async def process(ctx: Ctx, receipt_id: str) -> dict:
    """Background job: extract text and parse. Safe to re-run."""
    doc = await ctx.db[RECEIPTS].find_one({"_id": oid(receipt_id)})
    if not doc:
        raise NotFound("Receipt not found")
    await ctx.db[RECEIPTS].update_one(
        {"_id": doc["_id"]}, {"$set": {"status": "processing", "updated_at": utcnow()}}
    )
    try:
        if doc.get("raw_html"):
            text, ocr_conf = extract_text(doc["raw_html"].encode(), "text/html")
        else:
            data, _, ctype = await ctx.files.get(doc["file_id"])
            text, ocr_conf = extract_text(data, ctype)
        parsed = parse_receipt(text)
        status = (
            "parsed"
            if parsed["total"] or parsed["items"] or parsed["food_items"]
            else "needs_review"
        )
        update = {
            "status": status,
            "raw_text": text[:20000],
            "ocr_confidence": ocr_conf,
            "parsed": parsed,
            "error": None,
            "updated_at": utcnow(),
        }
    except Exception as exc:  # noqa: BLE001 - store the failure for the UI
        update = {
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}"[:300],
            "updated_at": utcnow(),
        }
    await ctx.db[RECEIPTS].update_one({"_id": doc["_id"]}, {"$set": update})
    return serialize({**doc, **update})


async def get(ctx: Ctx, user_id: str, receipt_id: str) -> dict:
    key = oid(receipt_id)
    doc = await ctx.db[RECEIPTS].find_one({"_id": key, "user_id": user_id}) if key else None
    if not doc:
        raise NotFound("Receipt not found")
    return serialize(doc)


async def list_recent(ctx: Ctx, user_id: str, limit: int = 20) -> list[dict]:
    docs = (
        await ctx.db[RECEIPTS]
        .find({"user_id": user_id}, {"raw_text": 0, "raw_html": 0})
        .sort("created_at", -1)
        .limit(limit)
        .to_list(length=limit)
    )
    return [serialize(d) for d in docs]


async def confirm(ctx: Ctx, user: Any, receipt_id: str, data: dict[str, Any]) -> dict:
    receipt = await get(ctx, user.id, receipt_id)
    if receipt["status"] == "confirmed" and receipt.get("purchase_id"):
        raise ValidationFailed("This receipt is already saved")
    payload = {
        **(receipt.get("parsed") or {}),
        **data,
        "source": "receipt",
        "receipt_id": receipt_id,
    }
    if receipt.get("member_id") and "owner_member_id" not in data:
        payload["owner_member_id"] = receipt["member_id"]
    config = await get_config(ctx.db)
    purchase = await purchases.create(ctx.db, ctx.pg, user.id, payload, config, user.member_ids())
    await ctx.db[RECEIPTS].update_one(
        {"_id": oid(receipt_id)},
        {"$set": {"status": "confirmed", "purchase_id": purchase["id"], "updated_at": utcnow()}},
    )
    return purchase


async def delete(ctx: Ctx, user_id: str, receipt_id: str) -> None:
    receipt = await get(ctx, user_id, receipt_id)
    if receipt.get("file_id"):
        await ctx.files.delete(receipt["file_id"])
    await ctx.db[RECEIPTS].delete_one({"_id": oid(receipt_id)})


async def file(ctx: Ctx, user_id: str, receipt_id: str) -> tuple[bytes, str, str]:
    receipt = await get(ctx, user_id, receipt_id)
    if not receipt.get("file_id"):
        raise NotFound("This receipt has no file")
    return await ctx.files.get(receipt["file_id"])


async def attach_html(ctx: Ctx, receipt_id: str, html: str | None, error: str | None) -> None:
    """Called by the crawl ingester when the sandbox returns a receipt page."""
    key = oid(receipt_id)
    if not key:
        return
    if error or not html:
        await ctx.db[RECEIPTS].update_one(
            {"_id": key},
            {"$set": {"status": "failed", "error": error or "Empty page", "updated_at": utcnow()}},
        )
        return
    await ctx.db[RECEIPTS].update_one(
        {"_id": key},
        {
            "$set": {
                "raw_html": html[:2_000_000],
                "content_type": "text/html",
                "status": "queued",
                "updated_at": utcnow(),
            }
        },
    )
    await ctx.jobs.enqueue("ocr.parse_receipt", receipt_id)


def serialize(doc: dict) -> dict:
    out = from_mongo(dict(doc))
    out["id"] = out.pop("_id")
    out.pop("raw_html", None)
    return out
