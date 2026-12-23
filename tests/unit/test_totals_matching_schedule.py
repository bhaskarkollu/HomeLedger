"""Receipt arithmetic, product matching and incoming-payment schedules (pure functions)."""

from datetime import date
from decimal import Decimal as D  # noqa: N817

from app.ingest.receipt_parser import parse_receipt
from app.ingest.totals import allocate, reconcile
from app.services import incoming
from app.services.matching import norm_gtin, score


def test_reconcile_fills_missing_tax_and_total() -> None:
    r = reconcile(D("100.00"), has_items=True, total=D("108.25"))
    assert r.tax == D("8.25") and r.tax_rate == D("8.25") and "tax" in r.derived
    assert r.ok
    r = reconcile(D("100.00"), has_items=True, tax=D("8.25"))
    assert r.total == D("108.25") and "total" in r.derived


def test_reconcile_repairs_misread_subtotal_using_typical_tax() -> None:
    # OCR read 449.98 for 419.98 and missed the tax line
    r = reconcile(D("419.98"), has_items=True, subtotal=D("449.98"), total=D("454.63"))
    assert r.subtotal == D("419.98") and r.tax == D("34.65") and r.ok


def test_reconcile_flags_missing_line_and_cash_change() -> None:
    r = reconcile(D("22.77"), has_items=True, subtotal=D("23.77"), tax=D("1.00"),
                  total=D("24.77"), paid=D("40.00"))  # fmt: skip
    codes = {c.code: c.ok for c in r.checks}
    assert codes["items_subtotal"] is False and codes["total"] is True
    assert r.paid == D("24.77") and "paid" in r.derived  # cash tendered is not the cost


def test_allocate_is_exact_to_the_cent() -> None:
    shares = allocate([D("12.99"), D("4.00"), D("1.29")], D("1.30"), [True, True, False])
    assert sum(shares) == D("1.30") and shares[2] == 0
    shares = allocate([D("0.01")] * 7, D("0.05"))
    assert sum(shares) == D("0.05")
    assert allocate([], D("1.00")) == []


def test_parser_sums_tax_lines_and_reads_tax_flags() -> None:
    text = """KROGER
12/14/2026
BANANAS            1.29 N
PAPER TOWELS      12.99 T
SUBTOTAL          14.28
STATE TAX          0.81
CITY TAX           0.26
TOTAL             15.35
"""
    r = parse_receipt(text)
    assert r["tax"] == "1.07" and r["tax_lines"] == ["0.81", "0.26"]
    assert r["tax_rate"] == "8.24"  # only the taxed line counts
    assert r["items"][0]["taxable"] is False and r["flags"] == []


def test_matching_identical_similar_and_different() -> None:
    t = "Sony WH-1000XM5 Wireless Noise Canceling Headphones"
    assert score(t, "Sony WH1000XM5 Noise Cancelling Over-Ear Headphones").kind == "identical"
    assert score(t, "Sony Wireless Noise Cancelling Headphone").kind == "similar"
    assert score(t, "Apple iPad 10.9 64GB").kind is None
    m = score(t, "Sony WH-1000XM4 Wireless Noise Canceling Headphones")
    assert m.kind == "similar" and "different model" in m.reason
    assert score("Samsung 65in TV", "Samsung 55in TV").kind is None
    assert score("x", "y", gtin="012345678905", offer_gtin="0012345678905").kind == "identical"
    assert norm_gtin("12345") is None


def test_due_dates_clamp_to_month_end_and_respect_until() -> None:
    p = {"frequency": "monthly", "expected_day": 31, "start_date": date(2026, 1, 1),
         "until_date": date(2026, 4, 15)}  # fmt: skip
    assert incoming.due_dates(p, date(2026, 1, 1), date(2026, 12, 31)) == [
        date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31)]  # fmt: skip
    q = {"frequency": "quarterly", "expected_day": 15, "start_date": date(2026, 1, 20)}
    assert incoming.due_dates(q, date(2026, 1, 1), date(2026, 12, 31)) == [
        date(2026, 4, 15), date(2026, 7, 15), date(2026, 10, 15)]  # fmt: skip
    assert incoming.latest_due(q, date(2026, 8, 1)) == date(2026, 7, 15)


def test_parse_reply() -> None:
    assert incoming.parse_reply("YES K7QZ2P") == (True, "K7QZ2P", None)
    assert incoming.parse_reply("no")[0] is False
    yes, code, when = incoming.parse_reply("Received 12/3\n> On Dec 3 HL wrote:", "Re: [HL-ABCD23]")
    assert yes is True and code == "ABCD23" and when is not None
    assert incoming.parse_reply("maybe later")[0] is None
