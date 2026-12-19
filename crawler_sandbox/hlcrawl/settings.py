"""Scrapy settings for the sandbox: polite, bounded, public-internet only."""

import os

BOT_NAME = "homeledger"
SPIDER_MODULES = ["hlcrawl.spiders"]
NEWSPIDER_MODULE = "hlcrawl.spiders"

USER_AGENT = "HomeLedgerBot/1.0 (self-hosted household price tracker)"
ROBOTSTXT_OBEY = True

CONCURRENT_REQUESTS = int(os.environ.get("SANDBOX_CONCURRENT_REQUESTS", "64"))
CONCURRENT_REQUESTS_PER_DOMAIN = int(os.environ.get("SANDBOX_PER_DOMAIN", "2"))
DOWNLOAD_DELAY = 2
RANDOMIZE_DOWNLOAD_DELAY = True
AUTOTHROTTLE_ENABLED = True
AUTOTHROTTLE_START_DELAY = 2
AUTOTHROTTLE_MAX_DELAY = 30
DOWNLOAD_TIMEOUT = 25
DOWNLOAD_MAXSIZE = 4 * 1024 * 1024
RETRY_ENABLED = True
RETRY_TIMES = 2
RETRY_HTTP_CODES = [429, 500, 502, 503, 504, 522, 524, 408]
COOKIES_ENABLED = False
TELNETCONSOLE_ENABLED = False
REDIRECT_MAX_TIMES = 5
HTTPCACHE_ENABLED = False

DOWNLOADER_MIDDLEWARES = {
    "hlcrawl.middlewares.PublicOnlyMiddleware": 50,
}
ITEM_PIPELINES = {
    "hlcrawl.pipelines.RedisResultPipeline": 300,
}

if int(os.environ.get("SANDBOX_PLAYWRIGHT_CONTEXTS", "4")) > 0:
    DOWNLOAD_HANDLERS = {
        "http": "scrapy_playwright.handler.ScrapyPlaywrightDownloadHandler",
        "https": "scrapy_playwright.handler.ScrapyPlaywrightDownloadHandler",
    }
    PLAYWRIGHT_MAX_CONTEXTS = int(os.environ.get("SANDBOX_PLAYWRIGHT_CONTEXTS", "4"))
    PLAYWRIGHT_LAUNCH_OPTIONS = {"headless": True}
    # Only requests with meta["playwright"]=True use the browser; the rest stay plain HTTP.

TWISTED_REACTOR = "twisted.internet.asyncioreactor.AsyncioSelectorReactor"
REQUEST_FINGERPRINTER_IMPLEMENTATION = "2.7"
FEED_EXPORT_ENCODING = "utf-8"
