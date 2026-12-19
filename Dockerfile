# syntax=docker/dockerfile:1.7
# HomeLedger app image: one image, role chosen by command (web, worker-ocr, worker-crawl, beat, migrate).
# The crawler sandbox has its own image (crawler_sandbox/, Phase 5).
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# OCR system packages are installed now so Phase 4 needs no image rework.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr poppler-utils libgl1 libglib2.0-0 curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv

# Dependency layer (cached until pyproject.toml changes)
COPY pyproject.toml ./
RUN python - <<'EOF' > /tmp/requirements.txt
import tomllib
print("\n".join(tomllib.load(open("pyproject.toml", "rb"))["project"]["dependencies"]))
EOF
RUN pip install -r /tmp/requirements.txt

COPY . .
RUN useradd --create-home --uid 10000 app && chown -R app:app /srv
USER app

EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --retries=5 \
  CMD curl -fsS http://localhost:8000/api/v1/health/live || exit 1
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
