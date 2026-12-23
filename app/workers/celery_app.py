"""Celery application shared by worker-ocr, worker-crawl and beat.

worker-ocr:   celery -A app.workers.celery_app worker -Q ocr --pool=prefork
worker-crawl: celery -A app.workers.celery_app worker -Q crawl --pool=threads
beat:         celery -A app.workers.celery_app beat
"""

from celery import Celery
from kombu import Queue

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.workers.schedule import BEAT_SCHEDULE

settings = get_settings()
configure_logging(settings.log_level, settings.log_json)

celery = Celery(
    "homeledger",
    broker=settings.broker_url,
    backend=settings.result_backend,
    include=["app.workers.tasks_ocr", "app.workers.tasks_crawl", "app.workers.tasks_notify"],
)
celery.conf.update(
    task_queues=(Queue("ocr"), Queue("crawl")),
    task_default_queue="crawl",
    task_routes={
        "ocr.*": {"queue": "ocr"},
        "crawl.*": {"queue": "crawl"},
        "notify.*": {"queue": "crawl"},
    },
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    result_expires=24 * 3600,
    timezone="UTC",
    enable_utc=True,
    beat_schedule=BEAT_SCHEDULE,
    broker_connection_retry_on_startup=True,
)

app = celery  # `celery -A app.workers.celery_app` looks for `app` or `celery`
