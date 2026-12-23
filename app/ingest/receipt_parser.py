"""Turn OCR / e-receipt text into a structured purchase draft.

Pure functions, no I/O, so they are easy to test against fixture text.
Every field gets a confidence (0..1); the review screen highlights anything < 0.7.
"""

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.core.util import money
from app.ingest.totals import reconcile

AMOUNT = r"-?\$?\s?\d{1,6}(?:,\d{3})*\.\d{2}-?"
AMOUNT_RE = re.compile(AMOUNT)
TRAILING_AMOUNT_RE = re.compile(rf"(?P<amount>{AMOUNT})\s*(?P<flag>[A-Z]{{0,2}})\s*$")
# Tax flags printed after an amount. Anything else (T, TX, A, X, ...) counts as taxable.
NON_TAXABLE_FLAGS = {"N", "NT", "E", "F", "FN", "Z"}
TAX_EXCLUDE = ["PRE-TAX", "PRETAX", "TAXABLE", "TAX EXEMPT", "NON-TAX", "NONTAX", "TAX ID", "TAX#"]
QTY_AT_RE = re.compile(r"(?P<qty>\d+)\s*@\s*\$?(?P<price>\d+\.\d{2})")
SKU_LINE_RE = re.compile(
    r"^\s*(?P<sku>[0-9][0-9\- ]{4,20}[0-9])\s*(?:(?P<qty>\d+)\s*@\s*\$?(?P<price>\d+\.\d{2}))?\s*$"
)
INLINE_SKU_RE = re.compile(r"\b(?P<sku>\d{6,14})\b")
CARD_RE = re.compile(
    r"\b(?P<brand>VISA|MASTERCARD|MC|AMEX|AMERICAN EXPRESS|DISCOVER|DEBIT)\b[^\n\d]*"
    r"(?:[*Xx•·.\- ]*)(?P<last4>\d{4})\b",
    re.I,
)
WALLET_RE = re.compile(r"\b(APPLE PAY|GOOGLE PAY|PAYPAL|SAMSUNG PAY)\b", re.I)
CASH_RE = re.compile(r"\bCASH\b", re.I)
RETURN_BY_RE = re.compile(r"RETURN(?:S)?\s*(?:BY|UNTIL|THROUGH)[:\s]*([0-9/\-]{6,10})", re.I)

DATE_PATTERNS = [
    (re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b"), "mdy4"),
    (re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{2})\b"), "mdy2"),
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), "iso"),
    (re.compile(r"\b(\d{1,2})-(\d{1,2})-(\d{2,4})\b"), "mdy_dash"),
    (re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{4})\b"), "d_mon_y"),
    (re.compile(r"\b([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})\b"), "mon_d_y"),
]
MONTHS = {
    m: i
    for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1
    )
}

TOTAL_KEYS = ["GRAND TOTAL", "TOTAL DUE", "BALANCE DUE", "AMOUNT DUE", "TOTAL"]
SUBTOTAL_KEYS = ["SUBTOTAL", "SUB TOTAL", "SUB-TOTAL"]
TAX_KEYS = ["SALES TAX", "TAX"]
TIP_KEYS = ["GRATUITY", "TIP"]
PAID_KEYS = ["AMOUNT PAID", "TOTAL PAID", "PAID", "CHARGED", "PAYMENT"]
DISCOUNT_WORDS = ["DISCOUNT", "COUPON", "SAVINGS", "OFFER", " OFF", "PROMO", "MARKDOWN", "REWARD"]
SKIP_WORDS = [
    "CHANGE",
    "CASH TENDERED",
    "AUTH",
    "APPROVAL",
    "REF #",
    "TERMINAL",
    "ITEMS SOLD",
    "THANK YOU",
    "BALANCE",
    "TENDER",
    "ACCOUNT",
    "VISA",
    "MASTERCARD",
    "AMEX",
    "DEBIT",
]
FOOD_SIGNALS = [
    "SERVER",
    "TABLE",
    "GUESTS",
    "GUEST",
    "COVERS",
    "GRATUITY",
    "TIP",
    "DINE IN",
    "DINE-IN",
    "TAKEOUT",
    "TAKE OUT",
    "CHECK #",
    "CHK",
    "RESTAURANT",
    "CAFE",
    "GRILL",
    "KITCHEN",
    "BAR ",
    "PIZZA",
    "BURGER",
    "TACO",
    "SUSHI",
]
GUESTS_RE = re.compile(r"\b(?:GUESTS?|COVERS?|PARTY OF)\s*[:#]?\s*(\d{1,2})", re.I)


def _lines(text: str) -> list[str]:
    return [ln.rstrip() for ln in text.replace("\r", "").split("\n") if ln.strip()]


def _parse_date(text: str) -> tuple[date | None, float]:
    for pattern, kind in DATE_PATTERNS:
        for m in pattern.finditer(text):
            try:
                if kind == "mdy4":
                    d = date(int(m[3]), int(m[1]), int(m[2]))
                elif kind == "mdy2":
                    d = date(2000 + int(m[3]), int(m[1]), int(m[2]))
                elif kind == "iso":
                    d = date(int(m[1]), int(m[2]), int(m[3]))
                elif kind == "mdy_dash":
                    y = int(m[3])
                    d = date(y if y > 99 else 2000 + y, int(m[1]), int(m[2]))
                elif kind == "d_mon_y":
                    d = date(int(m[3]), MONTHS[m[2][:3].lower()], int(m[1]))
                else:
                    d = date(int(m[3]), MONTHS[m[1][:3].lower()], int(m[2]))
            except (ValueError, KeyError):
                continue
            if 2000 <= d.year <= datetime.now().year + 1:
                return d, 0.9
    return None, 0.0


def _amount_after(line: str) -> Decimal | None:
    found = AMOUNT_RE.findall(line)
    if not found:
        return None
    raw = found[-1].replace(" ", "")
    negative = raw.endswith("-") or raw.startswith("-")
    value = money(raw.strip("-"))
    return -value if negative and value is not None else value


def _keyed_amount(
    lines: list[str], keys: list[str], exclude: list[str] | None = None
) -> tuple[Decimal | None, int | None]:
    """Last line whose label matches one of keys (in priority order)."""
    for key in keys:
        for idx in range(len(lines) - 1, -1, -1):
            upper = lines[idx].upper()
            if key in upper and not any(x in upper for x in (exclude or [])):
                value = _amount_after(lines[idx])
                if value is not None:
                    return value, idx
    return None, None


def _tax_total(lines: list[str], start: int) -> tuple[Decimal | None, list[Decimal]]:
    """Sum every tax line after the items (state + county + city ...).

    A printed "TOTAL TAX" / "TAX TOTAL" wins, because it already is that sum."""
    parts: list[Decimal] = []
    for idx in range(start, len(lines)):
        upper = lines[idx].upper()
        if "TAX" not in upper or any(x in upper for x in TAX_EXCLUDE):
            continue
        value = _amount_after(lines[idx])
        if value is None:
            continue
        if "TOTAL TAX" in upper or "TAX TOTAL" in upper:
            return value, [value]
        if any(k in upper for k in SUBTOTAL_KEYS) or (
            "TOTAL" in upper and "TAX" not in upper.split("TOTAL")[0]
        ):
            continue
        parts.append(value)
    return (sum(parts, Decimal("0.00")) if parts else None), parts


def _receipt_discounts(lines: list[str], start: int, stop: int) -> Decimal:
    """Coupons and savings printed below the subtotal (not attached to an item line)."""
    found = Decimal("0.00")
    for idx in range(start, stop):
        upper = lines[idx].upper()
        if not any(w in upper for w in DISCOUNT_WORDS) or "TOTAL SAVINGS" in upper:
            continue
        if "YOU SAVED" in upper or "SAVINGS TODAY" in upper:
            continue  # summaries of item-level discounts, not an extra discount
        value = _amount_after(lines[idx])
        if value is not None:
            found += abs(value)
    return found


def classify(text: str) -> tuple[str, float]:
    upper = text.upper()
    hits = sum(1 for s in FOOD_SIGNALS if s in upper)
    score = min(1.0, hits / 3)
    return ("food", score) if score >= 0.6 else ("retail", 1 - score)


def _store(lines: list[str]) -> tuple[str, float]:
    for line in lines[:4]:
        cleaned = re.sub(r"[^A-Za-z0-9&'. -]", "", line).strip()
        letters = sum(c.isalpha() for c in cleaned)
        if letters >= 3 and not AMOUNT_RE.search(line) and not _parse_date(line)[0]:
            return cleaned.title() if cleaned.isupper() else cleaned, 0.75
    return "", 0.0


def _location(lines: list[str]) -> str | None:
    loc_re = re.compile(r"([A-Za-z .]+),\s*([A-Z]{2})\b")
    for line in lines[:8]:
        m = loc_re.search(line)
        if m:
            return f"{m[1].strip()}, {m[2]}"
    return None


def _payment(text: str) -> tuple[str, str | None, float]:
    m = CARD_RE.search(text)
    if m:
        return "card", m["last4"], 0.9
    if WALLET_RE.search(text):
        return "wallet", None, 0.8
    if CASH_RE.search(text):
        return "cash", None, 0.7
    return "card", None, 0.3


def parse_receipt(text: str) -> dict[str, Any]:
    lines = _lines(text)
    kind, kind_conf = classify(text)
    store, store_conf = _store(lines)
    purchased, date_conf = _parse_date(text)
    payment_mode, last4, pay_conf = _payment(text)

    subtotal, sub_idx = _keyed_amount(lines, SUBTOTAL_KEYS)
    tip, _ = _keyed_amount(lines, TIP_KEYS, exclude=["SUGGESTED", "%"])
    total, total_idx = _keyed_amount(
        lines, TOTAL_KEYS, exclude=SUBTOTAL_KEYS + ["ITEMS", "TOTAL TAX", "TAX TOTAL", "SAVINGS"]
    )
    paid, _ = _keyed_amount(lines, PAID_KEYS, exclude=["UNPAID"])

    end = min(i for i in [sub_idx, total_idx, len(lines)] if i is not None)
    items, food_items = _items(lines, end, kind)
    tax, tax_parts = _tax_total(lines, end)
    extra_discount = _receipt_discounts(
        lines, end, total_idx if total_idx is not None and total_idx > end else len(lines)
    )

    item_sum = sum((i["paid"] for i in items), Decimal("0.00"))
    food_sum = sum((f["paid"] for f in food_items), Decimal("0.00"))
    discounts = sum((i["discount"] for i in items), Decimal("0.00"))
    gross = sum((i["unit_price"] * i["qty"] for i in items), Decimal("0.00")) + food_sum
    flagged = any(i.get("taxable") is False for i in items)
    taxable_base = (
        sum((i["paid"] for i in items if i.get("taxable") is not False), Decimal("0.00"))
        if flagged
        else None
    )

    rec = reconcile(
        item_sum + food_sum,
        has_items=bool(items or food_items),
        subtotal=subtotal,
        receipt_discount=extra_discount,
        tax=tax,
        tip=tip,
        total=total,
        paid=paid if paid is not None and paid > 0 else None,
        taxable_base=taxable_base,
    )
    subtotal, tax, total, paid = rec.subtotal, rec.tax, rec.total, rec.paid
    if not flagged:
        for i in items:
            i.pop("taxable", None)

    flags = []
    if any(c.code in ("total", "items_subtotal") and not c.ok for c in rec.checks):
        flags.append("totals_mismatch")
    if not items and not food_items:
        flags.append("no_line_items")

    rb_match = RETURN_BY_RE.search(text)
    return_by = _parse_date(rb_match[1])[0] if rb_match else None
    guests = GUESTS_RE.search(text)

    confidence = {
        "store": store_conf,
        "purchased_at": date_conf,
        "total": 0.9 if total is not None else 0.0,
        "tax": (0.6 if "tax" in rec.derived else 0.9) if tax is not None else 0.4,
        "payment_mode": pay_conf,
        "kind": kind_conf,
        "items": (0.9 if rec.ok else 0.8)
        if (items or food_items) and "totals_mismatch" not in flags
        else 0.4,
    }
    if "total" in rec.derived:
        confidence["total"] = 0.6
    return {
        "kind": kind,
        "store": store,
        "location": _location(lines),
        "purchased_at": purchased.isoformat() if purchased else None,
        "payment_mode": payment_mode,
        "card_last4": last4,
        "items": [_jsonable(i) for i in items],
        "food_items": [_jsonable(f) for f in food_items],
        "serves": int(guests[1]) if guests else None,
        "subtotal": _s(subtotal if subtotal is not None else gross),
        "discount_total": _s(discounts + extra_discount),
        "tax": _s(tax),
        "tax_lines": [_s(t) for t in tax_parts] if len(tax_parts) > 1 else [],
        "tax_rate": _s(rec.tax_rate),
        "tip": _s(tip),
        "total": _s(total),
        "paid": _s(paid if paid is not None and paid > 0 else total),
        "return_by": return_by.isoformat() if return_by else None,
        "flags": flags,
        "checks": [{**c, "diff": _s(c["diff"])} for c in rec.checks_json()],
        "derived": rec.derived,
        "confidence": confidence,
    }


def _items(lines: list[str], end: int, kind: str) -> tuple[list[dict], list[dict]]:
    items: list[dict] = []
    food: list[dict] = []
    start = 0
    # Skip header: everything up to the first line that ends in an amount.
    for idx, line in enumerate(lines[:end]):
        if TRAILING_AMOUNT_RE.search(line):
            start = idx
            break
    for idx in range(start, end):
        line = lines[idx]
        upper = line.upper()
        if any(w in upper for w in SKIP_WORDS) or any(k in upper for k in TOTAL_KEYS + TAX_KEYS):
            continue
        if any(k in upper for k in SUBTOTAL_KEYS):
            continue
        sku_line = SKU_LINE_RE.match(line)
        if sku_line and items:
            items[-1]["sku"] = items[-1]["sku"] or sku_line["sku"].strip()
            if sku_line["qty"]:
                _apply_qty(items[-1], int(sku_line["qty"]), Decimal(sku_line["price"]))
            continue
        m = TRAILING_AMOUNT_RE.search(line)
        if not m:
            continue
        amount = _amount_after(m["amount"]) or Decimal("0.00")
        label = line[: m.start()].strip(" .:\t")
        if not label:
            continue
        is_discount = amount < 0 or any(w in upper for w in DISCOUNT_WORDS)
        if is_discount and items:
            items[-1]["discount"] += abs(amount)
            items[-1]["paid"] = (items[-1]["paid"] - abs(amount)).quantize(Decimal("0.01"))
            continue
        if is_discount:
            continue
        qty_m = QTY_AT_RE.search(label)
        qty, unit = 1, amount
        if qty_m:
            qty, unit = int(qty_m["qty"]), Decimal(qty_m["price"])
            label = QTY_AT_RE.sub("", label).strip()
        sku = None
        sku_m = INLINE_SKU_RE.search(label)
        if sku_m:
            sku = sku_m["sku"]
            label = label.replace(sku, "").strip()
        name = re.sub(r"\s{2,}", " ", label).strip(" -")
        if len(name) < 2:
            continue
        if kind == "food":
            food.append(
                {
                    "dish": name.title() if name.isupper() else name,
                    "qty": qty,
                    "unit_price": unit,
                    "paid": amount,
                }
            )
        else:
            items.append(
                {
                    "name": name.title() if name.isupper() else name,
                    "sku": sku,
                    "qty": Decimal(qty),
                    "unit_price": unit,
                    "discount": Decimal("0.00"),
                    "paid": amount,
                    "taxable": (m["flag"] or "") not in NON_TAXABLE_FLAGS,
                }
            )
    return items, food


def _apply_qty(item: dict, qty: int, unit: Decimal) -> None:
    item["qty"] = Decimal(qty)
    item["unit_price"] = unit


def _s(value: Decimal | None) -> str | None:
    return f"{value:.2f}" if value is not None else None


def _jsonable(d: dict) -> dict:
    return {
        k: (
            f"{v:.2f}"
            if isinstance(v, Decimal) and k != "qty"
            else (str(v.normalize()) if isinstance(v, Decimal) else v)
        )
        for k, v in d.items()
    }
