"""Scrapy spiders: price (JSON-LD / OpenGraph / user API keys), deals, receipt_link."""

import json
from datetime import UTC, datetime
from pathlib import Path


def load_job(job_file: str) -> dict:
    return json.loads(Path(job_file).read_text())


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def load_api_keys() -> dict:
    """User-supplied retailer/affiliate API keys, mounted as a Docker secret (optional)."""
    path = Path("/run/secrets/retailer_keys")
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
