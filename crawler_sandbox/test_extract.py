"""Sandbox extractor tests (offline). Run: cd crawler_sandbox && python -m pytest -q"""

from decimal import Decimal

from hlcrawl.extract import extract_deals, extract_price
from hlcrawl.middlewares import is_public_host

PRODUCT = """<html><head>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"Product","name":"Sony WH-1000XM5",
 "brand":{"@type":"Brand","name":"Sony"},
 "offers":{"@type":"Offer","price":"359.99","priceCurrency":"USD",
           "availability":"https://schema.org/InStock"}}
</script></head><body></body></html>"""

GRAPH = """<html><head><script type="application/ld+json">
{"@graph":[{"@type":"WebPage"},{"@type":"Product","name":"iPad",
 "offers":[{"@type":"Offer","price":"529.00"},{"@type":"Offer","price":"499.00"}]}]}
</script></head></html>"""

OG = """<html><head><meta property="og:title" content="Nano Puff">
<meta property="product:price:amount" content="199.00">
<meta property="product:price:currency" content="USD"></head></html>"""

FEED = """<html><head><script type="application/ld+json">
{"@type":"ItemList","itemListElement":[
 {"@type":"ListItem","item":{"@type":"Product","name":"LEGO Botanicals","url":"https://shop.example/lego",
   "brand":"LEGO","category":"Toys",
   "offers":{"@type":"Offer","price":"39.99","priceValidUntil":"2026-12-31",
             "priceSpecification":{"referencePrice":"59.99"}}}},
 {"@type":"ListItem","item":{"@type":"Product","name":"No price"}}]}
</script></head></html>"""


def test_jsonld_offer() -> None:
    r = extract_price(PRODUCT, "https://shop.example/p")
    assert r["price"] == Decimal("359.99") and r["in_stock"] is True and r["source"] == "jsonld"


def test_graph_lowest_offer() -> None:
    assert extract_price(GRAPH, "https://shop.example/p")["price"] == Decimal("499.00")


def test_opengraph_fallback() -> None:
    r = extract_price(OG, "https://shop.example/p")
    assert r["price"] == Decimal("199.00") and r["source"] == "opengraph"


def test_no_structured_price() -> None:
    assert extract_price("<html><body>$12.00</body></html>", "https://x.example")["price"] is None


def test_deal_feed() -> None:
    deals = extract_deals(FEED, "https://shop.example/deals", "shop.example")
    assert len(deals) == 1
    d = deals[0]
    assert d["price"] == Decimal("39.99") and d["list_price"] == Decimal("59.99")
    assert d["tags"] == ["LEGO", "Toys"]


def test_ssrf_guard_blocks_private_hosts() -> None:
    assert not is_public_host("localhost")
    assert not is_public_host("127.0.0.1")
    assert not is_public_host("10.1.2.3")
    assert not is_public_host("169.254.169.254")


SEARCH_PAGE = """<html><head><script type="application/ld+json">
{"@context": "https://schema.org", "@type": "ItemList", "itemListElement": [
  {"@type": "ListItem", "position": 1, "item": {"@type": "Product",
    "name": "Sony WH1000XM5 Headphones", "url": "/p/1", "mpn": "WH1000XM5",
    "gtin13": "4548736132610", "brand": {"@type": "Brand", "name": "Sony"},
    "offers": {"@type": "Offer", "price": "329.00", "priceCurrency": "USD",
               "availability": "https://schema.org/InStock"}}},
  {"@type": "ListItem", "position": 2, "url": "/p/2"}
]}</script></head><body></body></html>"""


def test_extract_products_from_search_page() -> None:
    from hlcrawl.extract import extract_products

    found, follow = extract_products(SEARCH_PAGE, "https://shop.example/search?q=sony")
    assert len(found) == 1
    p = found[0]
    assert p["url"] == "https://shop.example/p/1" and str(p["price"]) == "329.00"
    assert p["gtin"] == "4548736132610" and p["mpn"] == "WH1000XM5" and p["brand"] == "Sony"
    assert follow == ["https://shop.example/p/2"]


def test_bestbuy_search_url_and_parse() -> None:
    from hlcrawl.spiders.market import bestbuy_offers, bestbuy_search

    url = bestbuy_search({"query": "Sony WH-1000XM5 headphones"}, "KEY", 5)
    assert "search=Sony" in url and "search=headphones" in url and "pageSize=5" in url
    assert "upc=123" in bestbuy_search({"gtin": "123"}, "KEY", 5)
    offers = bestbuy_offers(
        {"products": [{"sku": 1, "name": "Sony X", "salePrice": 299.99, "url": "https://bb/1",
                       "upc": "4548736132610", "modelNumber": "WH1000XM5"}]}
    )  # fmt: skip
    assert offers[0]["price"] == "299.99" and offers[0]["mpn"] == "WH1000XM5"
