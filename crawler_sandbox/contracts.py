"""Copy of the app's crawl contracts (app/crawl/contracts.py). Keep both in sync; the app
re-validates every result, so a mismatch is rejected rather than stored."""

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

JOBS_STREAM = "crawl:jobs"
RESULTS_STREAM = "crawl:results"
SANDBOX_GROUP = "sandbox"


class JobItem(BaseModel):
    tracked_item_id: str | None = None
    url: str
    domain: str | None = None
    needs_js: bool = False
    api_source: str | None = None
    sku: str | None = None


class CrawlJobV1(BaseModel):
    v: Literal[1] = 1
    job_id: str
    kind: Literal["price", "deal_feed", "receipt_link"]
    ref_id: str | None = None
    items: list[JobItem]


class DealV1(BaseModel):
    retailer: str
    title: str
    url: str
    price: Decimal
    list_price: Decimal | None = None
    currency: str = "USD"
    tags: list[str] = Field(default_factory=list)
    expires_at: datetime | None = None


class CrawlResultV1(BaseModel):
    v: Literal[1] = 1
    job_id: str
    kind: Literal["price", "deal_feed", "receipt_link"]
    ref_id: str | None = None
    tracked_item_id: str | None = None
    ok: bool
    price: Decimal | None = None
    currency: str | None = "USD"
    in_stock: bool | None = None
    source: Literal["api", "jsonld", "opengraph", "microdata", "html", "none"] = "none"
    observed_at: datetime
    deals: list[DealV1] = Field(default_factory=list)
    html: str | None = None
    error: str | None = None
