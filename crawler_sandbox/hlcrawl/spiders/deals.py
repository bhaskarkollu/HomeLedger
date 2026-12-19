"""Deal-feed spider: reads JSON-LD Product/Offer lists from admin-configured deal pages."""

from urllib.parse import urlsplit

import scrapy

from hlcrawl.extract import extract_deals
from hlcrawl.spiders import load_job, now_iso


class DealsSpider(scrapy.Spider):
    name = "deals"

    def __init__(self, job_file: str, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.job = load_job(job_file)

    async def start(self):  # Scrapy >= 2.13
        for request in self.start_requests():
            yield request

    def start_requests(self):
        for item in self.job["items"]:
            yield scrapy.Request(
                item["url"],
                callback=self.parse,
                errback=self.failed,
                meta={"item": item, "handle_httpstatus_all": True},
                dont_filter=True,
            )

    def parse(self, response):
        host = (urlsplit(response.url).hostname or "").removeprefix("www.")
        deals = extract_deals(response.text, response.url, host) if response.status == 200 else []
        for d in deals:
            d["price"] = str(d["price"])
            d["list_price"] = str(d["list_price"]) if d.get("list_price") else None
        yield {
            "v": 1,
            "job_id": self.job["job_id"],
            "kind": "deal_feed",
            "ok": response.status == 200,
            "observed_at": now_iso(),
            "deals": deals,
            "error": None if response.status == 200 else f"http {response.status}",
        }

    def failed(self, failure):
        yield {
            "v": 1,
            "job_id": self.job["job_id"],
            "kind": "deal_feed",
            "ok": False,
            "observed_at": now_iso(),
            "error": failure.type.__name__,
        }
