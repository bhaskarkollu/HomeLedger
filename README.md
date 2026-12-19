# HomeLedger

Self-hosted household marketplace tracker: purchases and receipts (local OCR), return windows and price drops, card statements, insurance and subscription renewals, events and watchlists, and deals matched to each family member. FastAPI + Jinja2/HTMX, MongoDB, PostgreSQL, Redis, Celery, and an isolated open-source crawler sandbox, all in Docker Compose.

**Status:** v0.2.0 — all MVP epics implemented (see [Implementation status](docs/TECHNICAL_PRODUCT_OWNER.md#11-implementation-status-v020)).

## Quick start

Requires Docker Desktop (or Docker Engine + Compose v2) and Python 3 (for the setup script).

```bash
python3 scripts/setup.py          # or ./scripts/setup.sh · .\scripts\setup.ps1 · make setup
```

The script creates `.env` (random `SECRET_KEY`) and `secrets/retailer_keys.json`, builds the images, starts 9 services, applies the Postgres migrations and Mongo indexes, seeds the accounts below, and waits until the app is healthy.

| Account | Password | What it is |
| --- | --- | --- |
| `test` | `test` | A sample household (3 people) with purchases, open return windows, a $40 price drop, events with gift lists, policies, a watchlist and deals |
| `admin` | `admin` | Admin role: application settings and user management at `/admin`. You are asked to change the password at first login |

| URL | What |
| --- | --- |
| http://localhost:8000 | App |
| http://localhost:8000/docs | Swagger UI (click **Authorize**, paste the `access_token` from `POST /api/v1/auth/login`) |
| http://localhost:8000/api/v1/meta/routes | JSON list of all API routes |
| http://localhost:8000/admin | Admin settings (admin role) |

Other commands: `python3 scripts/setup.py --status | --down | --reset-demo | --prod`, or `make logs`, `make seed`, `make reset-demo`, `make backup`.

> The `test` and `admin` accounts are for local use. For a home server run `python3 scripts/setup.py --prod` (no test user, no published database ports), then change the admin password.

## What's in the app

| Area | Screens | API (all under `/api/v1`) |
| --- | --- | --- |
| Sign-in | Login, register (or join via family invite link), logout, change password | `auth/*` |
| Onboarding | 5 steps: about you · hobbies · shopping · travel · family | `users/me`, `users/me/onboarding/{step}`, `family/*` |
| Dashboard | Alerts, KPIs, deals ranked by expiry and interest match, upcoming plans, return windows, spend by member × category (month/quarter/year) | `dashboard/*` |
| Purchases | Upload receipt photo/PDF (local Tesseract OCR) or paste a receipt link; review and confirm; manual entry; history with filters; collapsible return-window tracker with live prices | `purchases/*`, `receipts/*` |
| Spend | Card statement import (CSV/PDF), categorisation with learned rules, receipt matching (no double counting), spend by card / category / member | `statements/*`, `spend/cards` |
| Plans | Events with purchase lists (price-tracked by link), insurance and subscriptions with renewal countdowns | `events/*`, `policies/*` |
| Watchlist | Items and stores to watch, target price, price history sparkline, Buy now / Wait / Wait for sale advice | `watchlist/*` |
| Alerts | Price drops, target hits, return deadlines (7/3/1 d), renewals (30/7 d), events (14/3 d) | `alerts/*` |
| Admin | Return policies, merchant categories, crawl intervals, price-drop thresholds, reminder days, deal feeds, feature flags, users | `admin/*` |

## Data

**MongoDB** — `users` (profile, preferences, `family[]`), `purchasehistory`, `receipts` (+ GridFS bucket `files`), `deals` (TTL), `auth_tokens` (TTL), `invites` (TTL), `app_config`, `audit_log`. Documents carry `created_at` / `updated_at`.

**PostgreSQL** — `spend_ledger`, `card_statements`, `card_transactions`, `tracked_items`, `price_observations` (partitioned), `events`, `event_items`, `policies`, `alerts`. Every table has `created_at` and `updated_at` (kept current by a trigger). Migrations: `alembic/versions/`.

## Crawler sandbox

All retailer traffic runs in `crawler-sandbox`: open-source crawlers (Scrapy, scrapy-playwright, extruct) executed from their own shell, in their own image, read-only, non-root, with no database credentials. It can reach only Redis (internal network) and the internet. The app publishes jobs on `crawl:jobs` and ingests schema-validated results from `crawl:results`. Prices come from JSON-LD / OpenGraph data on product pages or from your own API keys in `secrets/retailer_keys.json` (see `secrets/README.md`).

## Development

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
docker compose up -d postgres redis      # tests need these two
make test lint                           # app tests + crawler sandbox tests
```

## Layout

```
HomeLedger/
├─ docker-compose.yml           # web, migrate, worker-ocr, worker-crawl, beat, crawler-sandbox, mongo, postgres, redis
├─ docker-compose.override.yml  # dev: hot reload, DB ports on localhost
├─ Dockerfile, Makefile, .env.example, pyproject.toml, alembic.ini
├─ scripts/                     # setup.py (+ .sh / .ps1 wrappers)
├─ alembic/versions/            # 0001 baseline, 0002 timestamps + feature columns
├─ app/
│  ├─ main.py                   # app factory, middleware, OpenAPI
│  ├─ core/                     # config, security, deps (auth), context, errors, logging, util
│  ├─ db/                       # mongo, postgres, redis, files (GridFS), index plan
│  ├─ api/v1/                   # auth, users/family, purchases/receipts/statements, plans/watchlist/alerts/dashboard/admin, health, meta
│  ├─ services/                 # business logic + data access per domain
│  ├─ ingest/                   # OCR, receipt parser, statement parsers, card-number masking
│  ├─ crawl/contracts.py        # crawl job/result schemas (v1)
│  ├─ workers/                  # Celery app, tasks (ocr, crawl), beat schedule
│  ├─ web/                      # page routes, templates, CSS, self-hosted HTMX + fonts
│  └─ cli/seed.py               # admin/admin, test/test and demo data
├─ crawler_sandbox/             # separate image: Scrapy spiders, runner, own shell
├─ secrets/                     # retailer_keys.json (git-ignored)
├─ tests/                       # unit, integration (API + browser flows + seed), fixtures
└─ docs/                        # product, technical, implementation guides; mockups
```

## Documents

| File | Audience |
| --- | --- |
| [docs/PRODUCT_OWNER.md](docs/PRODUCT_OWNER.md) | Product: vision, scope, user stories, metrics |
| [docs/TECHNICAL_PRODUCT_OWNER.md](docs/TECHNICAL_PRODUCT_OWNER.md) | Tech lead: ADRs, contracts, NFRs, implementation status |
| [docs/TECHNICAL_IMPLEMENTATION.md](docs/TECHNICAL_IMPLEMENTATION.md) | Engineers: setup, schemas, patterns, standards |
| [docs/DESIGN_GUIDE.md](docs/DESIGN_GUIDE.md) · [docs/mockups/](docs/mockups/index.html) | Original design and UI mockups |
