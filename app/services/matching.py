"""Decide whether a product found elsewhere is the same item you bought, or a similar one.

Identical  = same GTIN/UPC, or the same manufacturer model number, or the same retailer
             SKU at the same retailer.
Similar    = enough overlap in the product title (brand, type words, sizes) without a
             conflicting model number or size.

Pure functions, no I/O.
"""

import re
from dataclasses import dataclass

STOP = {
    "the", "and", "with", "for", "of", "a", "an", "in", "by", "to", "new", "sale", "free",
    "shipping", "pack", "item", "edition", "version", "w", "inch", "in.", "color", "size",
    "black", "white", "gray", "grey", "silver", "blue", "red", "green", "pink", "gold",
}  # fmt: skip
SIZE_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(gb|tb|mb|oz|fl oz|lb|lbs|ml|l|qt|ct|count|pk|pack|in|inch|\"|"
    r"mm|cm|w|mah|hz|k)\b",
    re.I,
)
MODEL_RE = re.compile(
    r"\b(?=[A-Za-z0-9-]*\d)(?=[A-Za-z0-9-]*[A-Za-z])[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*\b"
)
UNIT_ALIASES = {"inch": "in", '"': "in", "count": "ct", "pack": "pk", "lbs": "lb", "fl oz": "oz"}


@dataclass(frozen=True)
class Match:
    kind: str | None  # "identical", "similar" or None
    score: float
    reason: str


def norm_gtin(value: str | None) -> str | None:
    digits = re.sub(r"\D", "", value or "")
    if len(digits) not in (8, 12, 13, 14):
        return None
    return digits.zfill(14)  # UPC-A, EAN-13 and GTIN-14 compare equal once padded


def model_codes(*texts: str | None) -> set[str]:
    codes: set[str] = set()
    for text in texts:
        for m in MODEL_RE.finditer(text or ""):
            raw = m.group(0)
            code = raw.replace("-", "").upper()
            if len(code) < 4 or SIZE_RE.fullmatch(raw) or re.fullmatch(r"\d+[A-Z]{1,3}", code):
                continue  # "128GB", "65IN", "4K" are sizes, not model numbers
            codes.add(code)
    return codes


def sizes(text: str | None) -> set[str]:
    out = set()
    for num, unit in SIZE_RE.findall(text or ""):
        unit = UNIT_ALIASES.get(unit.lower(), unit.lower())
        out.add(f"{float(num):g}{unit}")
    return out


def _stem(word: str) -> str:
    if word.isdigit():
        return word
    word = re.sub(r"([a-z])\1+", r"\1", word)  # cancelling/canceling, coffee/cofee
    return word[:-1] if len(word) > 3 and word.endswith("s") else word


def tokens(text: str | None) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return {_stem(w) for w in words if w not in STOP and (len(w) > 1 or w.isdigit())}


def score(
    title: str,
    offer_title: str,
    *,
    gtin: str | None = None,
    offer_gtin: str | None = None,
    model: str | None = None,
    offer_mpn: str | None = None,
    sku: str | None = None,
    offer_sku: str | None = None,
    same_retailer: bool = False,
    brand: str | None = None,
    offer_brand: str | None = None,
    similar_threshold: float = 0.55,
) -> Match:
    g1, g2 = norm_gtin(gtin), norm_gtin(offer_gtin)
    if g1 and g2:
        if g1 == g2:
            return Match("identical", 1.0, "Same UPC/GTIN")
        return Match(None, 0.0, "Different UPC/GTIN")
    m1, m2 = model_codes(title, model), model_codes(offer_title, offer_mpn)
    common = m1 & m2
    if common:
        return Match("identical", 0.95, f"Same model {sorted(common)[0]}")
    if sku and offer_sku and same_retailer and sku.strip() == offer_sku.strip():
        return Match("identical", 0.95, "Same store SKU")

    t1, t2 = tokens(title), tokens(offer_title)
    if not t1 or not t2:
        return Match(None, 0.0, "No title to compare")
    overlap = len(t1 & t2) / len(t1 | t2)
    # Titles from other stores add marketing words; also credit coverage of our title
    coverage = len(t1 & t2) / len(t1)
    s = 0.5 * overlap + 0.5 * coverage
    reason = f"{len(t1 & t2)} of {len(t1)} title words match"
    b1, b2 = (brand or "").lower().strip(), (offer_brand or "").lower().strip()
    if b1 and b2:
        if b1 == b2 or b1 in b2 or b2 in b1:
            s += 0.1
        else:
            s -= 0.15
            reason += "; different brand"
    s1, s2 = sizes(title), sizes(offer_title)
    if s1 and s2 and not (s1 & s2):
        s -= 0.25
        reason += "; different size"
    if m1 and m2:  # both list model numbers and none agree: a different model
        s = min(s, similar_threshold + 0.1)
        reason += "; different model number"
    s = max(0.0, min(0.9, s))
    return Match("similar" if s >= similar_threshold else None, round(s, 3), reason)
