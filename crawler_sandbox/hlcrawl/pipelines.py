"""Validate each result against the contract and publish it on `crawl:results`."""

import os

import redis
from contracts import RESULTS_STREAM, CrawlResultV1


class RedisResultPipeline:
    def open_spider(self, spider=None):
        self.r = redis.Redis.from_url(
            os.environ.get("REDIS_URL", "redis://redis:6379/1"), decode_responses=True
        )

    def close_spider(self, spider=None):
        self.r.close()

    def process_item(self, item, spider=None):
        result = CrawlResultV1.model_validate(dict(item))
        self.r.xadd(
            RESULTS_STREAM, {"payload": result.model_dump_json()}, maxlen=50_000, approximate=True
        )
        return item
