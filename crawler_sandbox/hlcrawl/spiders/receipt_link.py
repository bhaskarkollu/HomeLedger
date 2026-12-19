"""Fetch a user-supplied e-receipt page and hand its HTML back to the app for parsing."""

import scrapy

from hlcrawl.spiders import load_job, now_iso

MAX_HTML = 2_000_000


class ReceiptLinkSpider(scrapy.Spider):
    name = "receipt_link"
    custom_settings = {"ROBOTSTXT_OBEY": False}  # a single page the user asked for

    def __init__(self, job_file: str, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.job = load_job(job_file)

    async def start(self):  # Scrapy >= 2.13
        for request in self.start_requests():
            yield request

    def start_requests(self):
        for item in self.job["items"][:1]:
            yield scrapy.Request(
                item["url"],
                callback=self.parse,
                errback=self.failed,
                meta={"handle_httpstatus_all": True},
                dont_filter=True,
            )

    def parse(self, response):
        ctype = response.headers.get("Content-Type", b"").decode("latin-1").lower()
        ok = response.status == 200 and "html" in ctype
        yield {
            "v": 1,
            "job_id": self.job["job_id"],
            "kind": "receipt_link",
            "ref_id": self.job.get("ref_id"),
            "ok": ok,
            "observed_at": now_iso(),
            "html": response.text[:MAX_HTML] if ok else None,
            "error": None if ok else f"http {response.status} {ctype[:40]}",
        }

    def failed(self, failure):
        yield {
            "v": 1,
            "job_id": self.job["job_id"],
            "kind": "receipt_link",
            "ref_id": self.job.get("ref_id"),
            "ok": False,
            "observed_at": now_iso(),
            "error": failure.type.__name__,
        }
