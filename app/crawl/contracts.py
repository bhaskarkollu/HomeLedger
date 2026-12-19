"""Versioned message contracts between the app and the isolated crawler sandbox (ADR-010).

The sandbox keeps a copy of the JSON shapes in crawler_sandbox/contracts.py.
Anything arriving on `crawl:results` is validated here before it is stored.
"""

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl, field_validator

JOBS_STREAM = "crawl:jobs"
RESULTS_STREAM = "crawl:results"
SANDBOX_GROUP = "sandbox"
APP_GROUP = "app"


class JobItem(BaseModel):
    tracked_item_id: str | None = None
    url: HttpUrl
    domain: str | None = None
    needs_js: bool = False
    api_source: str | None = None
    sku: str | None = None


class CrawlJobV1(BaseModel):
    v: Literal[1] = 1
    job_id: str
    kind: Literal["price", "deal_feed", "receipt_link"]
    ref_id: str | None = None  # receipt id for receipt_link
    items: list[JobItem]


class DealV1(BaseModel):
    retailer: str = Field(max_length=120)
    title: str = Field(max_length=300)
    url: HttpUrl
    price: Decimal = Field(gt=0, lt=100000)
    list_price: Decimal | None = Field(default=None, gt=0, lt=100000)
    currency: str = Field(default="USD", max_length=3)
    tags: list[str] = Field(default_factory=list, max_length=20)
    expires_at: datetime | None = None

    @field_validator("tags")
    @classmethod
    def _short_tags(cls, v: list[str]) -> list[str]:
        return [t.lower()[:40] for t in v]


class CrawlResultV1(BaseModel):
    v: Literal[1] = 1
    job_id: str
    kind: Literal["price", "deal_feed", "receipt_link"]
    ref_id: str | None = None
    tracked_item_id: str | None = None
    ok: bool
    price: Decimal | None = Field(default=None, gt=0, lt=100000)
    currency: str | None = Field(default="USD", max_length=3)
    in_stock: bool | None = None
    source: Literal["api", "jsonld", "opengraph", "microdata", "html", "none"] = "none"
    observed_at: datetime
    deals: list[DealV1] = Field(default_factory=list, max_length=200)
    html: str | None = Field(default=None, max_length=2_000_000)
    error: str | None = Field(default=None, max_length=300)
