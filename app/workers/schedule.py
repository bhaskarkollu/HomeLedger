"""Celery beat schedule."""

from typing import Any

from celery.schedules import crontab

BEAT_SCHEDULE: dict[str, dict[str, Any]] = {
    "crawl-dispatch-due": {"task": "crawl.dispatch_due", "schedule": 300.0},
    "crawl-ingest-results": {"task": "crawl.ingest_results", "schedule": 30.0},
    "crawl-deal-feeds": {
        "task": "crawl.dispatch_deal_feeds",
        "schedule": crontab(hour=3, minute=0),
    },
    "alerts-reminders": {"task": "crawl.reminders", "schedule": crontab(minute=5)},
    "ledger-reconcile": {"task": "crawl.reconcile_ledger", "schedule": crontab(hour=2, minute=0)},
    "ocr-heartbeat": {"task": "ocr.ping", "schedule": 600.0},
}
