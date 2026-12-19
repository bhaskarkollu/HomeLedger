"""Credit-card statement parsing: CSV (header detection) and PDF (text lines)."""

import csv
import hashlib
import io
import re
from datetime import date
from decimal import Decimal
from typing import Any

from app.core.util import as_date, money
from app.ingest.pan_mask import mask_pan
from app.ingest.receipt_parser import _parse_date

DATE_COLS = ["transaction date", "trans. date", "trans date", "date", "posted date", "post date"]
DESC_COLS = ["description", "merchant", "payee", "name", "details", "transaction"]
AMOUNT_COLS = ["amount", "transaction amount", "amount (usd)"]
DEBIT_COLS = ["debit", "charges", "charge"]
CREDIT_COLS = ["credit", "payments", "payment"]
CATEGORY_COLS = ["category", "type"]
CARD_COLS = ["card no.", "card number", "card", "account"]

ISSUER_HINTS = {
    "chase": "Chase",
    "american express": "Amex",
    "amex": "Amex",
    "capital one": "Capital One",
    "citi": "Citi",
    "discover": "Discover",
    "bank of america": "Bank of America",
    "wells fargo": "Wells Fargo",
}

ISSUER_CATEGORY_MAP = {
    "food & drink": "food",
    "restaurants": "food",
    "dining": "food",
    "groceries": "groceries",
    "supermarkets": "groceries",
    "travel": "travel",
    "airlines": "travel",
    "gas": "travel",
    "automotive": "travel",
    "shopping": "household",
    "merchandise": "household",
    "home": "household",
    "electronics": "electronics",
    "entertainment": "entertainment",
    "bills & utilities": "utilities",
    "utilities": "utilities",
    "clothing": "apparel",
}

PDF_LINE_RE = re.compile(
    r"^(?P<date>\d{1,2}/\d{1,2}(?:/\d{2,4})?)\s+(?:\d{1,2}/\d{1,2}(?:/\d{2,4})?\s+)?"
    r"(?P<desc>.+?)\s+(?P<amount>-?\$?\d{1,3}(?:,\d{3})*\.\d{2}-?)$"
)


def _pick(header: list[str], options: list[str]) -> int | None:
    lowered = [h.strip().lower() for h in header]
    for opt in options:
        if opt in lowered:
            return lowered.index(opt)
    for opt in options:
        for i, h in enumerate(lowered):
            if opt in h:
                return i
    return None


def detect_issuer(text: str) -> str | None:
    lower = text.lower()
    for hint, issuer in ISSUER_HINTS.items():
        if hint in lower:
            return issuer
    return None


def map_issuer_category(raw: str | None) -> str | None:
    if not raw:
        return None
    lower = raw.lower()
    for key, cat in ISSUER_CATEGORY_MAP.items():
        if key in lower:
            return cat
    return None


def dedupe_hash(card_last4: str | None, d: date, amount: Decimal, merchant: str) -> str:
    norm = re.sub(r"[^a-z0-9]", "", merchant.lower())[:40]
    return hashlib.sha256(f"{card_last4}|{d}|{amount}|{norm}".encode()).hexdigest()


def parse_csv(data: bytes, mapping: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Rows: {txn_date, merchant, amount (positive = spend), issuer_category, card_last4}."""
    text = data.decode("utf-8-sig", "replace")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    reader = list(csv.reader(io.StringIO(text), dialect))
    header_idx = next(
        (
            i
            for i, r in enumerate(reader[:15])
            if _pick(r, DATE_COLS) is not None and _pick(r, DESC_COLS) is not None
        ),
        None,
    )
    if header_idx is None:
        raise ValueError("Could not find date and description columns")
    header = reader[header_idx]
    m = mapping or {}
    di = m.get("date") if m.get("date") is not None else _pick(header, DATE_COLS)
    de = m.get("description") if m.get("description") is not None else _pick(header, DESC_COLS)
    am = m.get("amount") if m.get("amount") is not None else _pick(header, AMOUNT_COLS)
    db_ = _pick(header, DEBIT_COLS)
    cr = _pick(header, CREDIT_COLS)
    ca = _pick(header, CATEGORY_COLS)
    cd = _pick(header, CARD_COLS)
    if am is None and db_ is None:
        raise ValueError("Could not find an amount, debit or charges column")

    raw_amounts: list[Decimal] = []
    rows: list[dict[str, Any]] = []
    for r in reader[header_idx + 1 :]:
        if not r or len(r) <= max(i for i in [di, de] if i is not None):
            continue
        d = as_date(_norm_date(r[di]))
        if d is None:
            continue
        merchant = mask_pan(r[de].strip())
        if am is not None:
            amount = money(r[am], None)
        else:
            debit = money(r[db_], None) if db_ is not None and db_ < len(r) else None
            credit = money(r[cr], None) if cr is not None and cr < len(r) else None
            amount = debit if debit else (-credit if credit else None)
        if amount is None:
            continue
        raw_amounts.append(amount)
        card = re.sub(r"\D", "", r[cd])[-4:] if cd is not None and cd < len(r) else None
        rows.append(
            {
                "txn_date": d,
                "merchant": merchant,
                "amount": amount,
                "issuer_category": r[ca].strip() if ca is not None and ca < len(r) else None,
                "card_last4": card or None,
            }
        )
    # Some issuers export purchases as negative numbers: flip so spend is positive.
    if (
        am is not None
        and raw_amounts
        and sum(1 for a in raw_amounts if a < 0) > len(raw_amounts) / 2
    ):
        for row in rows:
            row["amount"] = -row["amount"]
    return rows


def _norm_date(value: str) -> str | None:
    value = value.strip()
    d = as_date(value)
    if d:
        return d.isoformat()
    parsed, _ = _parse_date(value)
    return parsed.isoformat() if parsed else None


def parse_pdf_text(text: str, year_hint: int) -> list[dict[str, Any]]:
    rows = []
    for line in text.splitlines():
        m = PDF_LINE_RE.match(line.strip())
        if not m:
            continue
        parts = m["date"].split("/")
        year = int(parts[2]) if len(parts) == 3 else year_hint
        year = year + 2000 if year < 100 else year
        try:
            d = date(year, int(parts[0]), int(parts[1]))
        except ValueError:
            continue
        raw = m["amount"].replace("$", "")
        negative = raw.endswith("-") or raw.startswith("-")
        amount = money(raw.strip("-"))
        if amount is None:
            continue
        desc = m["desc"].strip()
        if any(w in desc.upper() for w in ["PAYMENT THANK YOU", "AUTOPAY", "PAYMENT RECEIVED"]):
            negative = True
        rows.append(
            {
                "txn_date": d,
                "merchant": mask_pan(desc),
                "amount": -amount if negative else amount,
                "issuer_category": None,
                "card_last4": None,
            }
        )
    return rows


def card_last4_from_text(text: str) -> str | None:
    m = re.search(r"(?:ending in|account ending|card ending|xxxx|\*{4})\s*(\d{4})", text, re.I)
    return m[1] if m else None
