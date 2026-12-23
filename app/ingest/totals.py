"""Receipt arithmetic: reconcile items, subtotal, discounts, tax, tip, total and paid.

Used by the OCR parser (to repair a misread or missing figure) and by purchases
(to store a check list the purchases screen shows, and to spread tax and receipt-level
discounts across item lines so spend per family member is exact to the cent).

Pure functions, no I/O.
"""

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
TOLERANCE = Decimal("0.02")  # rounding slack per comparison
MAX_TAX_RATE = Decimal("0.16")  # above this a "tax" figure is almost certainly a misread


def q(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class Check:
    code: str
    ok: bool
    message: str
    diff: Decimal = ZERO

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "ok": self.ok, "message": self.message, "diff": self.diff}


@dataclass
class Reconciled:
    items_sum: Decimal  # sum of item lines after item-level discounts
    subtotal: Decimal | None
    receipt_discount: Decimal  # discounts printed below the items (not on a line)
    tax: Decimal | None
    tip: Decimal | None
    total: Decimal | None
    paid: Decimal | None
    tax_rate: Decimal | None = None  # percent, 2 dp
    derived: list[str] = field(default_factory=list)  # fields we computed or repaired
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    @property
    def status(self) -> str:
        return "ok" if self.ok else "check"

    def checks_json(self) -> list[dict[str, Any]]:
        return [c.as_dict() for c in self.checks]


def _close(a: Decimal | None, b: Decimal | None, tol: Decimal = TOLERANCE) -> bool:
    return a is not None and b is not None and abs(a - b) <= tol


def reconcile(
    items_sum: Decimal,
    *,
    has_items: bool,
    subtotal: Decimal | None = None,
    receipt_discount: Decimal = ZERO,
    tax: Decimal | None = None,
    tip: Decimal | None = None,
    total: Decimal | None = None,
    paid: Decimal | None = None,
    taxable_base: Decimal | None = None,
    repair: bool = True,
) -> Reconciled:
    """Check the receipt arithmetic and, with repair=True, fill in or fix one figure.

    The model is:  subtotal ≈ items_sum,   total = subtotal − receipt_discount + tax + tip.
    Repairs (each recorded in `derived`):
      * missing subtotal            -> items_sum
      * subtotal misread but items + tax + tip match the total -> subtotal = items_sum
      * missing tax                 -> total − subtotal + discount − tip, if 0..16 %
      * missing total               -> subtotal − discount + tax + tip
      * paid missing or > total (cash tendered) -> total
    """
    r = Reconciled(
        items_sum=q(items_sum),
        subtotal=subtotal,
        receipt_discount=abs(receipt_discount or ZERO),
        tax=tax,
        tip=tip,
        total=total,
        paid=paid,
    )
    disc, tip_v = r.receipt_discount, r.tip or ZERO

    if repair and has_items:
        if r.subtotal is None:
            r.subtotal = r.items_sum
            r.derived.append("subtotal")
        elif not _close(r.subtotal, r.items_sum) and r.total is not None:
            # Prefer the item lines when they explain the printed total and the subtotal doesn't
            via_items = q(r.items_sum - disc + (r.tax or ZERO) + tip_v)
            via_sub = q(r.subtotal - disc + (r.tax or ZERO) + tip_v)
            if _close(via_items, r.total) and not _close(via_sub, r.total):
                r.subtotal = r.items_sum
                r.derived.append("subtotal")
            # Some stores print the subtotal after the receipt discount
            elif _close(r.subtotal, r.items_sum - disc) and _close(
                q(r.subtotal + (r.tax or ZERO) + tip_v), r.total
            ):
                r.subtotal = r.items_sum
            # Tax not read: trust whichever base gives a typical sales-tax rate
            elif r.tax is None and r.items_sum > 0:
                tax_items = q(r.total - r.items_sum + disc - tip_v)
                tax_sub = q(r.total - r.subtotal + disc - tip_v)
                if _typical(tax_items, r.items_sum - disc) and not _typical(
                    tax_sub, r.subtotal - disc
                ):
                    r.subtotal = r.items_sum
                    r.derived.append("subtotal")
    base = r.subtotal if r.subtotal is not None else (r.items_sum if has_items else None)

    if repair and r.tax is None and r.total is not None and base is not None:
        guess = q(r.total - base + disc - tip_v)
        if ZERO <= guess <= q(base * MAX_TAX_RATE):
            r.tax = guess
            r.derived.append("tax")
    if repair and r.total is None and base is not None:
        r.total = q(base - disc + (r.tax or ZERO) + tip_v)
        r.derived.append("total")
    if repair and r.total is not None and (r.paid is None or r.paid > r.total + TOLERANCE):
        if r.paid is not None:
            r.derived.append("paid")  # cash tendered / change: the purchase cost is the total
        r.paid = r.total

    # ---- checks -------------------------------------------------------------------
    if has_items and r.subtotal is not None:
        diff = q(r.items_sum - r.subtotal)
        r.checks.append(
            Check(
                "items_subtotal",
                abs(diff) <= TOLERANCE,
                "Item lines add up to the subtotal"
                if abs(diff) <= TOLERANCE
                else f"Item lines are {_signed(diff)} {'more' if diff > 0 else 'less'} than "
                "the subtotal; a line may be missing, doubled or misread",
                diff,
            )
        )
    if base is not None and r.total is not None:
        expected = q(base - disc + (r.tax or ZERO) + tip_v)
        diff = q(r.total - expected)
        r.checks.append(
            Check(
                "total",
                abs(diff) <= TOLERANCE,
                "Subtotal − discounts + tax + tip equals the total"
                if abs(diff) <= TOLERANCE
                else f"Total is {_signed(diff)} {'higher' if diff > 0 else 'lower'} than "
                "subtotal − discounts + tax + tip",
                diff,
            )
        )
    if r.tax is not None and base is not None:
        tax_base = taxable_base if taxable_base and taxable_base > 0 else base - disc
        if tax_base and tax_base > 0:
            r.tax_rate = q(r.tax / tax_base * 100)
        plausible = r.tax_rate is None or ZERO <= r.tax_rate <= MAX_TAX_RATE * 100
        r.checks.append(
            Check(
                "tax_rate",
                plausible,
                f"Tax rate {r.tax_rate}%"
                if plausible and r.tax_rate is not None
                else (
                    f"Tax rate {r.tax_rate}% looks wrong; check the tax amount"
                    if r.tax_rate is not None
                    else "Tax recorded"
                ),
            )
        )
    if r.paid is not None and r.total is not None:
        diff = q(r.paid - r.total)
        r.checks.append(
            Check(
                "paid",
                abs(diff) <= TOLERANCE or diff < 0,  # gift card / split tender = paid < total
                "Amount paid matches the total"
                if abs(diff) <= TOLERANCE
                else (
                    f"Paid {_signed(-diff)} less than the total (split payment or gift card?)"
                    if diff < 0
                    else f"Paid {_signed(diff)} more than the total"
                ),
                diff,
            )
        )
    return r


def _typical(tax: Decimal, base: Decimal) -> bool:
    """US combined sales-tax rates sit roughly between 2 % and 12 %."""
    return base > 0 and Decimal("0.02") <= tax / base <= Decimal("0.12")


def _signed(d: Decimal) -> str:
    return f"${abs(d):,.2f}"


def allocate(amounts: list[Decimal], pool: Decimal, weights_mask: list[bool] | None = None):
    """Split `pool` across lines in proportion to `amounts`, exact to the cent.

    Largest-remainder rounding: the shares always add up to `pool`. Lines with
    weights_mask False (e.g. not taxable) get nothing.
    """
    n = len(amounts)
    if n == 0 or pool == 0:
        return [ZERO] * n
    mask = weights_mask or [True] * n
    weights = [a if (m and a > 0) else ZERO for a, m in zip(amounts, mask, strict=True)]
    total_w = sum(weights, ZERO)
    if total_w <= 0:
        weights = [a if a > 0 else ZERO for a in amounts]
        total_w = sum(weights, ZERO)
        if total_w <= 0:
            return [ZERO] * n
    cents = int(q(pool) * 100)
    sign = 1 if cents >= 0 else -1
    cents = abs(cents)
    raw = [Decimal(cents) * w / total_w for w in weights]
    floors = [int(x) for x in raw]
    left = cents - sum(floors)
    order = sorted(range(n), key=lambda i: (raw[i] - floors[i], weights[i]), reverse=True)
    for i in order[:left]:
        floors[i] += 1
    return [q(Decimal(sign * c) / 100) for c in floors]
