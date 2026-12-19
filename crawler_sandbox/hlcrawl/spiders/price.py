"""Price spider: user API key first, then structured data on the product page."""

import json
from decimal import Decimal
from urllib.parse import quote

import scrapy

from hlcrawl.extract import extract_price
from hlcrawl.spiders import load_api_keys, load_job, now_iso

# Retailer product APIs that accept a user-supplied key. Add entries as you obtain keys;
# each returns (url, parser). Keys live only in the sandbox (Docker secret `retailer_keys`).


def bestbuy_request(sku: str, key: str) -> str:
    return (
        f"https://api.bestbuy.com/v1/products(sku={quote(sku)})?apiKey={quote(key)}"
        "&show=sku,salePrice,regularPrice,onlineAvailability&format=json"
    )


def bestbuy_parse(body: dict) -> tuple[Decimal | None, bool | None]:
    products = body.get("products") or []
    if not products:
        return None, None
    p = products[0]
    price = p.get("salePrice") or p.get("regularPrice")
    return (Decimal(str(price)) if price else None), p.get("onlineAvailability")


API_SOURCES = {"bestbuy": (bestbuy_request, bestbuy_parse)}


class PriceSpider(scrapy.Spider):
    name = "price"

    def __init__(self, job_file: str, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.job = load_job(job_file)
        self.keys = load_api_keys()

    async def start(self):  # Scrapy >= 2.13
        for request in self.start_requests():
            yield request

    def start_requests(self):
        for item in self.job["items"]:
            meta = {"item": item, "handle_httpstatus_all": True}
            api = item.get("api_source")
            key = (self.keys.get(api) or {}).get("api_key") if api else None
            if api in API_SOURCES and key and item.get("sku"):
                build, _ = API_SOURCES[api]
                yield scrapy.Request(
                    build(item["sku"], key),
                    callback=self.parse_api,
                    errback=self.failed,
                    meta={**meta, "api": api},
                    dont_filter=True,
                )
            else:
                if item.get("needs_js"):
                    meta["playwright"] = True
                yield scrapy.Request(
                    item["url"],
                    callback=self.parse_page,
                    errback=self.failed,
                    meta=meta,
                    dont_filter=True,
                )

    def _result(self, item: dict, **fields) -> dict:
        return {
            "v": 1,
            "job_id": self.job["job_id"],
            "kind": "price",
            "tracked_item_id": item.get("tracked_item_id"),
            "observed_at": now_iso(),
            **fields,
        }

    def parse_api(self, response):
        item = response.meta["item"]
        if response.status != 200:
            yield self._result(item, ok=False, error=f"api http {response.status}")
            return
        _, parse = API_SOURCES[response.meta["api"]]
        try:
            price, in_stock = parse(json.loads(response.text))
        except ValueError:
            price, in_stock = None, None
        if price is None:
            yield self._result(item, ok=False, error="api returned no price")
        else:
            yield self._result(item, ok=True, price=str(price), in_stock=in_stock, source="api")

    def parse_page(self, response):
        item = response.meta["item"]
        if response.status != 200:
            yield self._result(item, ok=False, error=f"http {response.status}")
            return
        found = extract_price(response.text, response.url)
        if found.get("price") is None:
            yield self._result(item, ok=False, error="no_structured_price")
            return
        yield self._result(
            item,
            ok=True,
            price=str(found["price"]),
            in_stock=found["in_stock"],
            currency=found.get("currency") or "USD",
            source=found["source"],
        )

    def failed(self, failure):
        item = failure.request.meta.get("item", {})
        yield self._result(item, ok=False, error=f"{failure.type.__name__}"[:200])
