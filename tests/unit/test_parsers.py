from datetime import date, datetime, timedelta
from decimal import Decimal

from app.ingest.pan_mask import mask_pan
from app.ingest.receipt_parser import parse_receipt
from app.ingest.statements import dedupe_hash, parse_csv, parse_pdf_text
from app.services.alerts import is_price_drop
from app.services.app_config import AppConfig
from app.services.dashboard import period_range
from app.services.purchases import build_purchase, ledger_lines
from app.services.watchlist import advise

TARGET = """TARGET
Store T-1123 Atlanta, GA
12/03/2026 4:12 PM
DYSON V12 DETECT 649.99
072-04-1188
CIRCLE OFFER -20.00
UP&UP PAPER TOWEL 18.99
003-01-0447
CAT&JACK MITTENS 8.00
248-11-2093 2 @ 4.00
SUBTOTAL 656.98
TAX 8.9% 58.47
TOTAL 715.45
VISA ****4417 CHIP
RETURN BY 12/18/2026
"""

RESTAURANT = """OLIVE GARDEN
Atlanta, GA
Server: Jen  Table 12  Guests: 4
12/15/2026 7:40 PM
Chicken Alfredo 2 @ 18.99 37.98
Tour of Italy 22.49
Lemonade 3.99
Subtotal 64.46
Tax 5.80
Tip 12.00
Total 82.26
AMEX ending 1004
"""


def test_retail_receipt_fields() -> None:
    r = parse_receipt(TARGET)
    assert r["kind"] == "retail"
    assert r["store"] == "Target"
    assert r["location"] == "Atlanta, GA"
    assert r["purchased_at"] == "2026-12-03"
    assert (r["payment_mode"], r["card_last4"]) == ("card", "4417")
    assert r["total"] == "715.45" and r["tax"] == "58.47"
    assert r["return_by"] == "2026-12-18"
    names = [i["name"] for i in r["items"]]
    assert names == ["Dyson V12 Detect", "Up&Up Paper Towel", "Cat&Jack Mittens"]
    dyson = r["items"][0]
    assert (
        dyson["sku"] == "072-04-1188" and dyson["discount"] == "20.00" and dyson["paid"] == "629.99"
    )
    mittens = r["items"][2]
    assert mittens["qty"] == "2" and mittens["unit_price"] == "4.00"
    assert r["flags"] == []


def test_restaurant_receipt_fields() -> None:
    r = parse_receipt(RESTAURANT)
    assert r["kind"] == "food"
    assert r["serves"] == 4
    assert r["tip"] == "12.00" and r["total"] == "82.26"
    assert r["food_items"][0] == {
        "dish": "Chicken Alfredo",
        "qty": 2,
        "unit_price": "18.99",
        "paid": "37.98",
    }
    assert r["card_last4"] == "1004"


def test_pan_mask_only_masks_luhn_valid_numbers() -> None:
    text = "card 4111 1111 1111 1111 ref 1234567890123"
    masked = mask_pan(text)
    assert "4111 1111" not in masked and "•••• 1111" in masked
    assert "1234567890123" in masked  # fails Luhn: left alone


def test_csv_statement_negative_purchases_are_flipped() -> None:
    csv_data = (
        b"Transaction Date,Post Date,Description,Category,Type,Amount\n"
        b"12/01/2026,12/02/2026,STARBUCKS 123,Food & Drink,Sale,-5.75\n"
        b"12/03/2026,12/04/2026,DELTA AIR,Travel,Sale,-246.20\n"
        b"12/05/2026,12/05/2026,AUTOMATIC PAYMENT,,Payment,300.00\n"
    )
    rows = parse_csv(csv_data)
    assert [r["amount"] for r in rows] == [Decimal("5.75"), Decimal("246.20"), Decimal("-300.00")]
    assert rows[0]["txn_date"] == date(2026, 12, 1)
    assert rows[1]["issuer_category"] == "Travel"


def test_csv_statement_debit_credit_columns() -> None:
    csv_data = (
        b"Date,Description,Debit,Credit\n2026-12-01,COSTCO,212.40,\n2026-12-02,REFUND,,20.00\n"
    )
    rows = parse_csv(csv_data)
    assert rows[0]["amount"] == Decimal("212.40") and rows[1]["amount"] == Decimal("-20.00")


def test_pdf_statement_lines() -> None:
    text = (
        "12/01 NETFLIX.COM 22.99\n12/02 12/03 SHELL OIL 5712 $48.30\n12/04 PAYMENT THANK YOU 100.00"
    )
    rows = parse_pdf_text(text, 2026)
    assert [r["amount"] for r in rows] == [Decimal("22.99"), Decimal("48.30"), Decimal("-100.00")]


def test_dedupe_hash_ignores_merchant_punctuation() -> None:
    d = date(2026, 12, 1)
    assert dedupe_hash("1004", d, Decimal("5.75"), "STARBUCKS #123") == dedupe_hash(
        "1004", d, Decimal("5.75"), "starbucks 123"
    )


def test_build_purchase_totals_and_return_window() -> None:
    cfg = AppConfig()
    p = build_purchase(
        "u1",
        {
            "store": "Best Buy",
            "purchased_at": "2026-12-01",
            "items": [{"name": "Headphones", "qty": 1, "unit_price": "399.99", "discount": "0"}],
            "tax": "35.60",
        },
        cfg,
        [],
    )
    assert p["total"] == Decimal("435.59")
    assert p["return_by"] == date(2026, 12, 16)  # best buy = 15 days
    assert p["category"] == "electronics"
    lines = ledger_lines("pid", p)
    assert sum(line["amount"] for line in lines) == p["paid"]


def test_build_purchase_receipt_subtotal_after_discounts_has_no_false_flag() -> None:
    parsed = parse_receipt(TARGET)
    p = build_purchase("u1", parsed, AppConfig(), [])
    assert p["total"] == Decimal("715.45") and "totals_mismatch" not in p["flags"]
    assert sum(line["amount"] for line in ledger_lines("x", p)) == Decimal("715.45")


def test_price_drop_rule() -> None:
    assert is_price_drop(Decimal("399.99"), Decimal("359.99"), 2, 3)
    assert not is_price_drop(Decimal("10.00"), Decimal("9.90"), 2, 3)
    assert is_price_drop(Decimal("10.00"), Decimal("9.50"), 2, 3)  # 5%


def test_advice_rules() -> None:
    now = date(2026, 6, 15)
    base = datetime(2026, 6, 15)
    flat_low = [(base - timedelta(days=i), Decimal("100")) for i in range(30, 0, -1)]
    assert advise(flat_low, None, now=now).action == "BUY_NOW"
    falling = [(base - timedelta(days=13 - i), Decimal(200 - i * 5)) for i in range(14)]
    history = [(base - timedelta(days=60), Decimal("120"))] + falling
    assert advise(history, None, now=now).action == "WAIT"
    assert advise(history, Decimal("150"), now=now).action == "BUY_NOW"
    assert advise([], None, now=now).action == "NO_DATA"


def test_period_range() -> None:
    assert period_range("month", date(2026, 12, 18)) == (date(2026, 12, 1), date(2026, 12, 31))
    assert period_range("quarter", date(2026, 11, 2)) == (date(2026, 10, 1), date(2026, 12, 31))
    assert period_range("year", date(2026, 2, 2)) == (date(2026, 1, 1), date(2026, 12, 31))


def test_ocr_image_end_to_end() -> None:
    """Needs the tesseract binary (installed in the Docker image)."""
    import shutil
    from pathlib import Path

    import pytest

    if not shutil.which("tesseract"):
        pytest.skip("tesseract not installed")
    from app.ingest.ocr import extract_text

    data = (Path(__file__).parents[1] / "fixtures" / "target_receipt.jpg").read_bytes()
    text, conf = extract_text(data, "image/jpeg")
    r = parse_receipt(text)
    assert conf > 0.7
    assert r["store"] == "Target" and r["total"] == "706.74" and r["card_last4"] == "4417"
    assert [i["paid"] for i in r["items"]] == ["629.99", "18.99"]
