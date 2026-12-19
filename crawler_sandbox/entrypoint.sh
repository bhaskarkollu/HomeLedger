#!/bin/sh
# Crawler sandbox shell: read jobs from Redis, run Scrapy spiders, publish results.
set -eu
cd /opt/crawler
echo "crawler-sandbox: starting consumer (spider processes: ${SANDBOX_SPIDER_PROCS:-4})"
exec python -u runner.py
