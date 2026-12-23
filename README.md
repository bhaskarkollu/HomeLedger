# HomeLedger

Self-hosted household marketplace tracker: purchases and receipts (local OCR), return windows and price drops, card statements, insurance and subscription renewals, events and watchlists, and deals matched to each family member. FastAPI + Jinja2/HTMX, MongoDB, PostgreSQL, Redis, Celery, and an isolated open-source crawler sandbox, all in Docker Compose.

**Status:** v0.3.0 — MVP plus totals checks with tax split, other-store price search, email/SMS alerts and digests, and recurring incoming payments (see [Implementation status](docs/TECHNICAL_PRODUCT_OWNER.md#11-implementation-status)).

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
| Purchases | Upload receipt photo/PDF (local Tesseract OCR) or paste a receipt link; review and confirm; manual entry with a live totals check; history with filters; **totals check** per purchase (items vs subtotal, tax rate, total, paid) with one-click fixes; tax and coupons split across lines; card-statement match; collapsible return-window tracker ("returnable now") with live prices and **cheaper elsewhere** (same or similar item) | `purchases/*`, `receipts/*`, `returns/open`, `purchases/{id}/totals · fix-totals · market · check-now` |
| Spend | Card statement import (CSV/PDF), categorisation with learned rules, receipt matching (no double counting), spend by card / category / member | `statements/*`, `spend/cards` |
| Plans | Events with purchase lists (price-tracked by link), insurance and subscriptions with renewal countdowns | `events/*`, `policies/*` |
| Watchlist | Items and stores to watch, target price, price history sparkline, Buy now / Wait / Wait for sale advice | `watchlist/*` |
| Incoming payments | Editable table of rent, interest, fees, commission and referrals (from, amount, expected day, frequency, until, last received, Email/SMS alerts); after each expected date asks "did it arrive?" by email/SMS once a day for a week, reads YES/NO replies (email links, email reply, SMS reply), then shows unconfirmed payments as **Due** in red | `incoming-payments/*`, `inbound/sms`, `inbound/email` |
| Alerts | Price drops, same item cheaper elsewhere, target hits, return deadlines (7, 2, 1 days and the last day), renewals (30/7 d), events (14/3 d), payments overdue | `alerts/*` |
| Email & SMS | Per-user switches (email, text, daily digest, weekly summary, returns, prices, payments, plans), test message, message history; SMTP and your own Twilio account, or log-only until configured | `notifications/*` |
| Admin | Return policies, merchant categories, crawl intervals, price-drop thresholds, reminder days, deal feeds, digest/check hours, other-store search sources, feature flags, outbox, users | `admin/*` |

## Data

**MongoDB** — `users` (profile, preferences, `family[]`, `notify` switches), `purchasehistory`, `receipts` (+ GridFS bucket `files`), `deals` (TTL), `auth_tokens` (TTL), `invites` (TTL), `app_config`, `audit_log`, `notifications` (email/SMS outbox). Documents carry `created_at` / `updated_at`.

**PostgreSQL** — `spend_ledger`, `card_statements`, `card_transactions`, `tracked_items`, `price_observations` (partitioned), `market_offers`, `events`, `event_items`, `policies`, `alerts`, `incoming_payments`, `incoming_cycles`. Every table has `created_at` and `updated_at` (kept current by a trigger). Migrations: `alembic/versions/`.

## Email and SMS

Out of the box every email and text is only **recorded** (Admin → Outbox, Profile → Recent messages), so nothing leaves the machine. To deliver them, set in `.env` and restart:

* `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` — any mail provider's SMTP (Gmail app password, Fastmail, SES, Postmark ...)
* `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM` — your Twilio number. For SMS replies, point the number's incoming-message webhook at `PUBLIC_BASE_URL/api/v1/inbound/sms` (needs a public URL)
* `IMAP_HOST`, `IMAP_USER`, `IMAP_PASSWORD` — optional: the mailbox that receives replies to `SMTP_FROM`, read every 5 minutes for YES/NO answers
* `PUBLIC_BASE_URL` (links in messages) and `APP_TIMEZONE` (the default time zone for users who haven't picked one)

**Time zones.** Every timestamp is stored in UTC. Each user picks a time zone in onboarding or Profile (sign-up pre-fills it from the browser); "today", return deadlines, payment due dates, the 8 am digest and 9 am payment checks, and every time shown on screen or in an email follow that user's zone. The API returns UTC.

Digests, reminders and searches run only for **active users** (signed in within 60 days; Admin can change it).

## Crawler sandbox

All retailer traffic runs in `crawler-sandbox`: open-source crawlers (Scrapy, scrapy-playwright, extruct) executed from their own shell, in their own image, read-only, non-root, with no database credentials. It can reach only Redis (internal network) and the internet. The app publishes jobs on `crawl:jobs` and ingests schema-validated results from `crawl:results`. Prices come from JSON-LD / OpenGraph data on product pages or from your own API keys in `secrets/retailer_keys.json` (see `secrets/README.md`). For items still inside their return window, the `market` spider also searches the stores an admin lists (Admin → Search other stores: a search URL with `{q}`, read for structured product data only, or `api:bestbuy` with your key) and the app scores each result as the same item (UPC, model number) or a similar one.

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
