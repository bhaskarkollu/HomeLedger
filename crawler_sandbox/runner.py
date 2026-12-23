"""Sandbox consumer: reads `crawl:jobs`, runs one `scrapy crawl` subprocess per job
(up to SANDBOX_SPIDER_PROCS in parallel) and acknowledges the job when the spider exits.
Results are published by the Scrapy pipeline, not here."""

import asyncio
import json
import os
import socket
import tempfile
from pathlib import Path

import redis.asyncio as aioredis
from contracts import JOBS_STREAM, SANDBOX_GROUP, CrawlJobV1

REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/1")
PROCS = int(os.environ.get("SANDBOX_SPIDER_PROCS", "4"))
JOB_TIMEOUT = int(os.environ.get("SANDBOX_JOB_TIMEOUT_S", "900"))
CONSUMER = os.environ.get("HOSTNAME", socket.gethostname())
SPIDERS = {
    "price": "price",
    "deal_feed": "deals",
    "receipt_link": "receipt_link",
    "market": "market",
}


async def ensure_group(r: aioredis.Redis) -> None:
    try:
        await r.xgroup_create(JOBS_STREAM, SANDBOX_GROUP, id="0", mkstream=True)
    except Exception as exc:  # noqa: BLE001
        if "BUSYGROUP" not in str(exc):
            raise


async def run_job(r: aioredis.Redis, sem: asyncio.Semaphore, msg_id: str, payload: str) -> None:
    async with sem:
        try:
            job = CrawlJobV1.model_validate_json(payload)
        except Exception as exc:  # noqa: BLE001 - malformed job: drop it
            print(f"bad job {msg_id}: {exc}")
            await r.xack(JOBS_STREAM, SANDBOX_GROUP, msg_id)
            return
        with tempfile.NamedTemporaryFile("w", suffix=".json", dir="/tmp", delete=False) as f:
            json.dump(job.model_dump(mode="json"), f)
            job_file = f.name
        try:
            proc = await asyncio.create_subprocess_exec(
                "scrapy",
                "crawl",
                SPIDERS[job.kind],
                "-a",
                f"job_file={job_file}",
                "-s",
                "LOG_LEVEL=INFO",
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=JOB_TIMEOUT)
            except TimeoutError:
                proc.kill()
                print(f"job {job.job_id} timed out")
        finally:
            await asyncio.to_thread(Path(job_file).unlink, missing_ok=True)
            await r.xack(JOBS_STREAM, SANDBOX_GROUP, msg_id)


async def main() -> None:
    r = aioredis.from_url(
        REDIS_URL,
        decode_responses=True,
        socket_timeout=30,
        socket_connect_timeout=10,
        health_check_interval=30,
    )
    await ensure_group(r)
    sem = asyncio.Semaphore(PROCS)
    tasks: set[asyncio.Task] = set()
    print(f"consumer {CONSUMER} waiting for jobs on {JOBS_STREAM}")
    while True:
        try:
            await consume_once(r, sem, tasks)
        except (aioredis.ConnectionError, aioredis.TimeoutError, OSError) as exc:
            print(f"redis unavailable ({type(exc).__name__}); retrying in 3 s")
            await asyncio.sleep(3)


async def consume_once(r: aioredis.Redis, sem: asyncio.Semaphore, tasks: set) -> None:
    # Also reclaim jobs left pending by a crashed replica for more than 30 minutes.
    try:
        claimed = await r.xautoclaim(
            JOBS_STREAM, SANDBOX_GROUP, CONSUMER, 30 * 60 * 1000, "0-0", count=PROCS
        )
        reclaimed = claimed[1] if claimed else []
    except Exception:  # noqa: BLE001
        reclaimed = []
    fresh = await r.xreadgroup(SANDBOX_GROUP, CONSUMER, {JOBS_STREAM: ">"}, count=PROCS, block=5000)
    batch = list(reclaimed) + [m for _, msgs in (fresh or []) for m in msgs]
    for msg_id, fields in batch:
        if not fields:
            continue
        t = asyncio.create_task(run_job(r, sem, msg_id, fields.get("payload", "{}")))
        tasks.add(t)
        t.add_done_callback(tasks.discard)


if __name__ == "__main__":
    asyncio.run(main())
