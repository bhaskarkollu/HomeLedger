# Isolated crawler sandbox (ADR-010). Open-source crawlers only; no app code, no DB drivers.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright

COPY requirements.txt /tmp/requirements.txt
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 \
 && rm -rf /var/lib/apt/lists/* \
 && pip install -r /tmp/requirements.txt \
 && if [ "${INSTALL_PLAYWRIGHT:-1}" = "1" ]; then playwright install --with-deps chromium; fi

RUN useradd --uid 10001 --create-home crawler
WORKDIR /opt/crawler
COPY --chown=root:root . .
RUN chmod -R a+rX /opt/crawler
USER crawler

# The sandbox's own shell runs the consumer loop; spiders run as subprocesses.
ENTRYPOINT ["/bin/sh", "/opt/crawler/entrypoint.sh"]
