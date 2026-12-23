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


Kind = Literal["price", "deal_feed", "receipt_link", "market"]


class JobItem(BaseModel):
    tracked_item_id: str | None = None
    url: HttpUrl | None = None  # required for price / deal_feed / receipt_link
    domain: str | None = None
    needs_js: bool = False
    api_source: str | None = None
    sku: str | None = None
    # market search (kind="market"): what to look for elsewhere
    query: str | None = Field(default=None, max_length=200)
    gtin: str | None = Field(default=None, max_length=20)
    brand: str | None = Field(default=None, max_length=80)
    model: str | None = Field(default=None, max_length=80)


class MarketSourceV1(BaseModel):
    name: str
    search_url: str | None = None  # template containing {q}
    api: str | None = None  # key looked up in the sandbox's retailer_keys secret


class CrawlJobV1(BaseModel):
    v: Literal[1] = 1
    job_id: str
    kind: Kind
    ref_id: str | None = None  # receipt id for receipt_link
    items: list[JobItem]
    sources: list[MarketSourceV1] = Field(default_factory=list)  # market only
    max_results: int = Field(default=8, ge=1, le=30)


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


class OfferV1(BaseModel):
    """A product found by a market search (same or similar item at another seller)."""

    source: str = Field(max_length=60)
    retailer: str = Field(max_length=120)
    title: str = Field(max_length=300)
    url: HttpUrl
    price: Decimal = Field(gt=0, lt=100000)
    currency: str = Field(default="USD", max_length=3)
    in_stock: bool | None = None
    gtin: str | None = Field(default=None, max_length=20)
    sku: str | None = Field(default=None, max_length=40)
    mpn: str | None = Field(default=None, max_length=80)
    brand: str | None = Field(default=None, max_length=80)


class CrawlResultV1(BaseModel):
    v: Literal[1] = 1
    job_id: str
    kind: Kind
    ref_id: str | None = None
    tracked_item_id: str | None = None
    ok: bool
    price: Decimal | None = Field(default=None, gt=0, lt=100000)
    currency: str | None = Field(default="USD", max_length=3)
    in_stock: bool | None = None
    source: Literal["api", "jsonld", "opengraph", "microdata", "html", "none"] = "none"
    observed_at: datetime
    deals: list[DealV1] = Field(default_factory=list, max_length=200)
    offers: list[OfferV1] = Field(default_factory=list, max_length=100)
    html: str | None = Field(default=None, max_length=2_000_000)
    error: str | None = Field(default=None, max_length=300)
