"""Notification, market-search and incoming-payment jobs (crawl queue: I/O bound)."""

from app.workers.celery_app import celery
from app.workers.runner import jsonable, run


@celery.task(name="notify.deliver_alerts")
def deliver_alerts() -> int:
    from app.services import notify

    return run(notify.deliver_alerts)


@celery.task(name="notify.digests")
def digests() -> int:
    from app.services import notify

    return run(notify.digests)


@celery.task(name="notify.retry_failed")
def retry_failed() -> int:
    from app.services import notify

    return run(notify.retry_failed)


@celery.task(name="notify.poll_inbox")
def poll_inbox() -> int:
    from app.services import inbox

    return run(inbox.poll)


@celery.task(name="notify.incoming_payments")
def incoming_payments() -> dict:
    from app.services import incoming

    return jsonable(run(incoming.process))


@celery.task(name="notify.market_search")
def market_search() -> int:
    from app.services import market

    return run(market.dispatch)
