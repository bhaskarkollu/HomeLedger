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
    # Active users: market search for items still in their return window + watchlist
    "market-search": {"task": "notify.market_search", "schedule": crontab(minute=20)},
    # Email / SMS
    "notify-alerts": {"task": "notify.deliver_alerts", "schedule": 300.0},
    "notify-digests": {"task": "notify.digests", "schedule": crontab(minute=10)},
    "notify-retry": {"task": "notify.retry_failed", "schedule": 1800.0},
    "notify-inbox": {"task": "notify.poll_inbox", "schedule": 300.0},
    # Recurring incoming payments: cycles, daily "did you receive it?" checks, overdue
    "incoming-payments": {"task": "notify.incoming_payments", "schedule": crontab(minute=15)},
}
