"""Price extraction from structured data only: JSON-LD Product/Offer, then OpenGraph/microdata.
No retailer-specific CSS scraping (ADR-010)."""

from decimal import Decimal, InvalidOperation
from typing import Any

import extruct

IN_STOCK = ("instock", "instoreonly", "onlineonly", "limitedavailability", "presale")


def _dec(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        d = Decimal(str(value).replace(",", "").replace("$", "").strip())
    except InvalidOperation:
        return None
    return d if 0 < d < 100000 else None


def _products(node: Any) -> list[dict]:
    out: list[dict] = []
    if isinstance(node, list):
        for n in node:
            out += _products(n)
    elif isinstance(node, dict):
        t = node.get("@type")
        types = t if isinstance(t, list) else [t]
        if "Product" in types or "ProductGroup" in types:
            out.append(node)
        for key in ("@graph", "itemListElement", "item", "hasVariant"):
            if key in node:
                out += _products(node[key])
    return out


def _offer_price(offers: Any) -> tuple[Decimal | None, Decimal | None, bool | None, str | None]:
    if isinstance(offers, list):
        best = None
        for o in offers:
            cand = _offer_price(o)
            if cand[0] is not None and (best is None or cand[0] < best[0]):
                best = cand
        return best or (None, None, None, None)
    if not isinstance(offers, dict):
        return None, None, None, None
    if offers.get("@type") == "AggregateOffer":
        price = _dec(offers.get("lowPrice") or offers.get("price"))
        high = _dec(offers.get("highPrice"))
    else:
        price = _dec(offers.get("price") or (offers.get("priceSpecification") or {}).get("price"))
        high = None
    avail = str(offers.get("availability", "")).lower().rsplit("/", 1)[-1]
    in_stock = True if avail in IN_STOCK else (False if avail else None)
    currency = offers.get("priceCurrency")
    if "offers" in offers and price is None:
        return _offer_price(offers["offers"])
    return price, high, in_stock, currency


def extract_price(html: str, url: str) -> dict[str, Any]:
    data = extruct.extract(
        html, base_url=url, syntaxes=["json-ld", "opengraph", "microdata"], errors="ignore"
    )
    for product in _products(data.get("json-ld", [])):
        price, high, in_stock, currency = _offer_price(product.get("offers"))
        if price is not None:
            return {
                "price": price,
                "list_price": high,
                "in_stock": in_stock,
                "currency": currency or "USD",
                "source": "jsonld",
                "title": product.get("name"),
                "brand": _brand(product),
            }
    for product in _products([m for m in data.get("microdata", [])]):
        props = product.get("properties", product)
        price, high, in_stock, currency = _offer_price(props.get("offers"))
        if price is not None:
            return {
                "price": price,
                "list_price": high,
                "in_stock": in_stock,
                "currency": currency or "USD",
                "source": "microdata",
                "title": props.get("name"),
                "brand": None,
            }
    for og in data.get("opengraph", []):
        props = dict(og.get("properties", []))
        price = _dec(props.get("product:price:amount") or props.get("og:price:amount"))
        if price is not None:
            return {
                "price": price,
                "list_price": None,
                "in_stock": None,
                "currency": props.get("product:price:currency", "USD"),
                "source": "opengraph",
                "title": props.get("og:title"),
                "brand": None,
            }
    return {"price": None, "source": "none"}


def extract_deals(html: str, url: str, retailer: str) -> list[dict[str, Any]]:
    data = extruct.extract(html, base_url=url, syntaxes=["json-ld"], errors="ignore")
    deals = []
    for product in _products(data.get("json-ld", [])):
        price, high, _, currency = _offer_price(product.get("offers"))
        offers = product.get("offers") or {}
        offer = offers[0] if isinstance(offers, list) and offers else offers
        list_price = high or _dec(
            (offer.get("priceSpecification") or {}).get("referencePrice")
            if isinstance(offer, dict)
            else None
        )
        name = product.get("name")
        link = product.get("url") or (offer.get("url") if isinstance(offer, dict) else None)
        if price is None or not name or not link:
            continue
        tags = [t for t in [_brand(product), product.get("category")] if isinstance(t, str)]
        deals.append(
            {
                "retailer": retailer,
                "title": str(name)[:300],
                "url": link,
                "price": price,
                "list_price": list_price,
                "currency": currency or "USD",
                "tags": tags[:20],
                "expires_at": offer.get("priceValidUntil") if isinstance(offer, dict) else None,
            }
        )
    return deals[:200]


def _brand(product: dict) -> str | None:
    b = product.get("brand")
    if isinstance(b, dict):
        return b.get("name")
    return b if isinstance(b, str) else None
