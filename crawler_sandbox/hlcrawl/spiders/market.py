"""Market spider: look for the same or similar product at other sellers.

Sources come from the job (admin config), never from pages. Each source is either
  * a search-page template ("https://shop.example/search?q={q}") read for JSON-LD /
    microdata products only (no retailer-specific scraping, ADR-010), following up to
    `max_results` product links that list no price, or
  * a retailer API that takes your own key from the `retailer_keys` secret.
One result is published per (item, source) and per followed product page.
"""

import json
from decimal import Decimal
from urllib.parse import quote, quote_plus, urlsplit

import scrapy

from hlcrawl.extract import extract_product_page, extract_products
from hlcrawl.spiders import load_api_keys, load_job, now_iso

BESTBUY_SHOW = "sku,name,salePrice,regularPrice,url,upc,modelNumber,manufacturer,onlineAvailability"


def bestbuy_search(item: dict, key: str, limit: int) -> str | None:
    if item.get("gtin"):
        where = f"upc={quote(item['gtin'])}"
    else:
        words = [w for w in (item.get("query") or "").split() if w.isalnum()][:6]
        if not words:
            return None
        where = "&".join(f"search={quote(w)}" for w in words)
    return (
        f"https://api.bestbuy.com/v1/products({where})?apiKey={quote(key)}"
        f"&show={BESTBUY_SHOW}&pageSize={limit}&format=json"
    )


def bestbuy_offers(body: dict) -> list[dict]:
    out = []
    for p in body.get("products") or []:
        price = p.get("salePrice") or p.get("regularPrice")
        if not price or not p.get("url") or not p.get("name"):
            continue
        out.append(
            {
                "source": "bestbuy",
                "retailer": "Best Buy",
                "title": str(p["name"])[:300],
                "url": p["url"],
                "price": str(Decimal(str(price))),
                "in_stock": p.get("onlineAvailability"),
                "gtin": p.get("upc"),
                "sku": str(p.get("sku")) if p.get("sku") else None,
                "mpn": p.get("modelNumber"),
                "brand": p.get("manufacturer"),
            }
        )
    return out


SEARCH_APIS = {"bestbuy": (bestbuy_search, bestbuy_offers)}


def _retailer(url: str, fallback: str) -> str:
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    return host or fallback


class MarketSpider(scrapy.Spider):
    name = "market"

    def __init__(self, job_file: str, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.job = load_job(job_file)
        self.keys = load_api_keys()
        self.limit = int(self.job.get("max_results") or 8)

    async def start(self):  # Scrapy >= 2.13
        for request in self.start_requests():
            yield request

    def start_requests(self):
        for item in self.job["items"]:
            query = (item.get("query") or "").strip()
            for src in self.job.get("sources") or []:
                meta = {"item": item, "source": src["name"], "handle_httpstatus_all": True}
                api = src.get("api")
                if api:
                    key = (self.keys.get(api) or {}).get("api_key")
                    if api not in SEARCH_APIS or not key:
                        continue  # no key configured for this API: skip quietly
                    url = SEARCH_APIS[api][0](item, key, self.limit)
                    if url:
                        yield scrapy.Request(
                            url,
                            callback=self.parse_api,
                            errback=self.failed,
                            meta={**meta, "api": api},
                            dont_filter=True,
                        )
                elif src.get("search_url") and query:
                    yield scrapy.Request(
                        src["search_url"].replace("{q}", quote_plus(query)),
                        callback=self.parse_search,
                        errback=self.failed,
                        meta=meta,
                        dont_filter=True,
                    )

    def _result(self, item: dict, **fields) -> dict:
        return {
            "v": 1,
            "job_id": self.job["job_id"],
            "kind": "market",
            "tracked_item_id": item.get("tracked_item_id"),
            "observed_at": now_iso(),
            **fields,
        }

    def parse_api(self, response):
        item = response.meta["item"]
        if response.status != 200:
            yield self._result(item, ok=False, error=f"api http {response.status}")
            return
        try:
            offers = SEARCH_APIS[response.meta["api"]][1](json.loads(response.text))
        except ValueError:
            offers = []
        yield self._result(item, ok=bool(offers), offers=offers[: self.limit])

    def parse_search(self, response):
        item, source = response.meta["item"], response.meta["source"]
        if response.status != 200:
            yield self._result(item, ok=False, error=f"http {response.status}")
            return
        products, follow = extract_products(response.text, response.url, self.limit)
        offers = [
            {**p, "price": str(p["price"]), "source": source,
             "retailer": _retailer(p["url"], source)}
            for p in products
        ]  # fmt: skip
        yield self._result(
            item, ok=bool(offers), offers=offers, error=None if offers else "no_products"
        )
        for link in follow[: max(0, self.limit - len(offers))]:
            yield scrapy.Request(
                link,
                callback=self.parse_product,
                errback=self.failed,
                meta={"item": item, "source": source, "handle_httpstatus_all": True},
            )

    def parse_product(self, response):
        item, source = response.meta["item"], response.meta["source"]
        if response.status != 200:
            return
        p = extract_product_page(response.text, response.url)
        if p:
            offer = {**p, "price": str(p["price"]), "source": source,
                     "retailer": _retailer(p["url"], source)}  # fmt: skip
            yield self._result(item, ok=True, offers=[offer])

    def failed(self, failure):
        item = failure.request.meta.get("item", {})
        yield self._result(item, ok=False, error=f"{failure.type.__name__}"[:200])
