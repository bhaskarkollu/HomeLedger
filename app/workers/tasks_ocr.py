"""OCR queue (CPU-bound, prefork processes): receipts and card statements."""

import structlog

from app.workers.celery_app import celery
from app.workers.runner import jsonable, run

log = structlog.get_logger("worker.ocr")


@celery.task(name="ocr.ping")
def ping() -> str:
    log.info("heartbeat", queue="ocr")
    return "pong"


@celery.task(name="ocr.parse_receipt", bind=True, max_retries=2, default_retry_delay=30)
def parse_receipt(self, receipt_id: str) -> dict:
    from app.services import receipts

    result = run(receipts.process, receipt_id)
    log.info("receipt_parsed", receipt_id=receipt_id, status=result.get("status"))
    return jsonable({"id": result["id"], "status": result.get("status")})


@celery.task(name="ocr.import_statement", bind=True, max_retries=1, default_retry_delay=30)
def import_statement(self, statement_id: str) -> dict:
    from app.services import statements

    result = run(statements.process, statement_id)
    log.info("statement_imported", statement_id=statement_id, status=result.get("status"))
    return jsonable(result)
