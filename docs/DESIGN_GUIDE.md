# Household Marketplace Tracker — Design & Implementation Guide

Dec 16, 2026 · @Bhaskar Kollu

## Overview

HomeLedger (working name) is a self-hosted household marketplace tracker: one place to log every purchase, catch return windows and price drops, track insurance and subscription renewals, and watch deals that fit each family member’s interests. It ships as a Docker Compose stack: FastAPI, MongoDB, PostgreSQL, Redis and a background worker pool.

**In scope for v1**

- Login, registration and a multi-step onboarding profile (user, hobbies, shopping and travel preferences, family members)
- Dashboard: deals ranked by expiry, upcoming events, spend by family member and category
- Purchase history: manual entry plus receipt upload (image, PDF, link) parsed by OCR, including restaurant receipts
- Return-window tracker with price-drop alerts and return reminders
- Credit-card statement import (CSV, PDF) into spend history by card and category
- Policies and subscriptions: insurance (personal, home, auto, rental, travel), memberships, renewals
- Upcoming events with gift or purchase lists, and a watchlist of items and stores with buy-timing advice
- Swagger / OpenAPI for every endpoint; responsive UI for phone, tablet and desktop

**Out of scope for v1**: payments, bank-account linking (Plaid-style aggregation), native mobile apps, multi-tenant SaaS hosting.

| Persona | Main jobs |
| --- | --- |
| Household owner | Onboards family, uploads receipts, reviews spend, acts on return and renewal alerts |
| Family member (linked) | Sees own purchases and events; may register as a full user from the invite link |
| Integrator | Calls the REST API via Swagger docs and API tokens |

## Architecture

Eight containers: seven built from one app image plus an isolated crawler-sandbox image: `web` serves the API and UI, `beat` schedules work, `worker-ocr` and `worker-crawl` do the heavy lifting off the request path, and Mongo, Postgres and Redis keep their data in named volumes on the host.

![Docker Compose architecture: app containers plus isolated crawler-sandbox](architecture.png)

The web container answers every request in milliseconds and hands slow work to Redis queues; OCR scales by adding CPU processes, crawling by adding async fetch capacity, and both write results straight to the databases the web app reads.

## Data model

MongoDB holds document-shaped, schema-flexible data (profiles, receipts, OCR output, crawled deals); PostgreSQL holds relational, time-series and aggregate data where joins, constraints and fast `GROUP BY` matter (spend ledger, price history, alerts, renewals).

| Store | Collection / table | Holds | Key indexes |
| --- | --- | --- | --- |
| Mongo | `users` | userId, name, DOB, address, phone, employer, profession, hobbies\[\], shopping prefs, travel prefs, `auth` (email, bcrypt hash), `family[]` | unique `auth.email`, `userId` |
| Mongo | `purchasehistory` | header (store, location, date, payment mode, totals) + `items[]` (name, sku, item no, qty, price, discount, paid) or `food_items[]` (dish, qty, serves), `owner_member_id`, `return_by`, `source` | `userId + purchase_date`, `owner_member_id`, `items.sku` |
| Mongo | `receipts` | file ref (GridFS), source type (image / pdf / link), raw OCR text, parse confidence, parser version, status | `userId + status` |
| Mongo | `deals` | crawled or API deal: retailer, title, url, price, category tags, `expires_at` | TTL on `expires_at`, text index on title, tags |
| Postgres | `spend_ledger` | one row per spend line from receipts and card statements: user, member, category, merchant, amount, date, source | `(user_id, member_id, txn_date)`, BRIN on `txn_date` |
| Postgres | `card_statements`, `card_transactions` | statement file, card last 4, period; raw txn rows with category | `(card_id, txn_date)`, dedupe hash unique |
| Postgres | `tracked_items` | items under return window or on a watchlist: url, retailer, baseline price, return\_by, kind (`return` / `watch` / `event`) | `(kind, next_check_at)` |
| Postgres | `price_observations` | time series: tracked\_item\_id, price, in\_stock, observed\_at | partitioned by month |
| Postgres | `events`, `event_items` | birthdays, anniversaries, meetups; gift or purchase lists per event | `(user_id, event_date)` |
| Postgres | `policies` | insurance (personal, home, auto, rental, travel) and subscriptions: provider, premium, cycle, start, expiry, auto-renew | `(user_id, expiry_date)` |
| Postgres | `alerts` | price drop, return deadline, renewal due, deal expiring; status, sent\_at | `(user_id, status, due_at)` |

**Family members** live inside the owner’s `users` document as `family[]` (username, name, DOB, relationship, `address_same_as_owner` or own address, optional `linked_user_id`). The “Register as user” link mints a one-time invite token; on signup the new account’s `userId` is written back to `linked_user_id`, so purchases tagged to that member stay visible to both.

**Write path**: every confirmed purchase is written to Mongo `purchasehistory` and, in the same request, its line items are projected into Postgres `spend_ledger`. The dashboard’s spend summaries read only Postgres, so they stay fast as history grows.

## API design

All endpoints sit under `/api/v1`, use JWT bearer auth (access 15 min, refresh 7 days, refresh token in an httpOnly cookie for the web UI), and are documented automatically by FastAPI at `/docs` (Swagger UI), `/redoc`, and `/openapi.json`. A convenience endpoint `GET /api/v1/meta/routes` returns a flat JSON list of every route, method and tag for integrators.

| Tag | Method and path | Purpose |
| --- | --- | --- |
| Auth | `POST /auth/register`, `POST /auth/login`, `POST /auth/refresh`, `POST /auth/logout` | Account lifecycle; logout revokes the refresh token |
| Users | `GET/PUT /users/me`, `PUT /users/me/onboarding/{step}` | Profile and step-wise onboarding save |
| Family | `GET/POST /family`, `PUT/DELETE /family/{memberId}`, `POST /family/{memberId}/invite` | Members and register-as-user invites |
| Dashboard | `GET /dashboard/summary`, `GET /dashboard/deals`, `GET /dashboard/spend?group=member,category&from&to` | Cards, ranked deals, spend rollups |
| Purchases | `GET/POST /purchases`, `GET/PUT/DELETE /purchases/{id}`, `GET /purchases/returns?within=30d` | History CRUD and open return windows |
| Receipts | `POST /receipts/upload` (multipart), `POST /receipts/link`, `GET /receipts/{id}`, `POST /receipts/{id}/confirm` | Upload, poll parse status, confirm into a purchase |
| Statements | `POST /statements/upload`, `GET /statements`, `GET /spend/cards` | Card CSV / PDF import, spend by card |
| Policies | `GET/POST /policies`, `PUT/DELETE /policies/{id}` | Insurance and subscriptions with expiry |
| Events | `GET/POST /events`, `PUT/DELETE /events/{id}`, `POST /events/{id}/items` | Upcoming activities and their purchase lists |
| Watchlist | `GET/POST /watchlist`, `DELETE /watchlist/{id}`, `GET /watchlist/{id}/prices`, `GET /watchlist/{id}/advice` | Watched items, price history, buy-timing advice |
| Alerts | `GET /alerts`, `POST /alerts/{id}/dismiss` | Price-drop, return, renewal reminders |
| Meta | `GET /health`, `GET /meta/routes` | Liveness and route listing |

Long-running work (OCR, statement parsing, price checks) returns `202 Accepted` with a job id; the UI polls `GET /jobs/{id}` or listens on a Server-Sent Events stream at `/stream` for live updates.

## Receipt and statement ingestion

Receipts are parsed fully offline with Tesseract OCR plus rule-based extraction, so no receipt data leaves the machine by default; an optional LLM or cloud OCR adapter can be switched on per install for harder receipts.

**Receipt pipeline** (runs in the worker, not the API process)

1. **Accept**: image (JPG, PNG, HEIC), PDF, or URL. Files go to GridFS; links are fetched by the crawler sandbox, never by the app, and HTML e-receipts are parsed directly with no OCR.
2. **Normalize**: OpenCV deskew, grayscale, adaptive threshold; PDFs with a text layer skip OCR via `pdfplumber`, scanned PDFs are rasterized with `pdf2image`.
3. **OCR**: Tesseract (`pytesseract`, `--psm 4`) returns text with line boxes and confidence.
4. **Classify**: retail vs restaurant, using keyword and layout signals (table, server, gratuity, covers, dine-in).
5. **Extract**: store, address, date and time, payment mode and card last 4, subtotal, tax, discounts, total, paid amount; line items with SKU or item number, quantity, unit price, line discount, paid after discount. Restaurant receipts produce `food_items[]` with dish, quantity, serves or covers, plus tip.
6. **Validate**: line sum plus tax minus discounts must equal total within $0.05; mismatches flag the receipt for review.
7. **Return window**: `return_by` = purchase date + the retailer’s policy days from a `return_policies` seed table (default 30, user-editable).
8. **Confirm**: the user reviews the parsed form, picks the family member it belongs to (defaults to logged-in user), edits and saves. Only then is it written to `purchasehistory` and `spend_ledger`.

**Credit card statements**

- **CSV**: column-mapping profiles for common issuers (Chase, Amex, Capital One, Citi, Discover) plus a manual mapper for unknown layouts; the mapping is remembered per card.
- **PDF**: `pdfplumber` table extraction with issuer-specific regex fallbacks.
- Each transaction gets a category from the issuer’s own category when present, else a merchant-keyword rule table (food, travel, electronics, groceries, apparel, utilities, subscriptions, other). Users can recategorize; the merchant rule is learned.
- A dedupe hash (card, date, amount, merchant) prevents double counting on re-import, and a matcher links a card transaction to an existing receipt when card last 4, amount and date (±2 days) agree, so the spend is counted once.

## Price monitoring and crawling

Price checks run offline in a dedicated worker container: a scheduler enqueues due items, I/O-bound fetches run concurrently on an asyncio event loop with thread pools for blocking parsers, and CPU-bound OCR runs in a separate process pool, so neither slows the API.

| Workload | Concurrency model | Why |
| --- | --- | --- |
| Page and API fetches | asyncio + `httpx.AsyncClient`, global cap 64, per-domain semaphore 2, jittered delay 2–5 s | Network-bound; hundreds of items per minute without hammering one retailer |
| JS-rendered pages | Playwright pool of 4 headless Chromium contexts | Only for retailers that need it; expensive |
| HTML / JSON parsing | `ThreadPoolExecutor` (8 threads) via `run_in_executor` | Keeps the event loop free while `selectolax` / `extruct` parse |
| OCR and PDF parsing | Celery queue `ocr`, prefork processes = CPU cores | CPU-bound; real parallelism past the GIL |
| Scheduling | Celery beat every 5 min selects `tracked_items` where `next_check_at <= now()` using `FOR UPDATE SKIP LOCKED` | Lets several crawler replicas share work safely |

**Check cadence**: items inside a return window are checked every 6 hours, tightening to every 2 hours in the last 3 days; watchlist and event items every 12 hours; deal feeds every 24 hours. Results append to `price_observations`.

**Crawler isolation**: all retailer traffic runs in a separate `crawler-sandbox` container that executes open-source crawlers (Scrapy spiders, scrapy-playwright for JS pages, extruct for JSON-LD) from its own shell. It holds no database credentials, mounts no app code, runs read-only as non-root on an egress-only network, and exchanges data with the app only through two Redis streams: `crawl:jobs` in and `crawl:results` out (normalized JSON). `worker-crawl` becomes a dispatcher that enqueues due items and ingests results, so the app itself never calls a retailer.

**Price sources, in order of preference**: user-supplied affiliate or product API keys (called from inside the sandbox); structured data on the product page (schema.org `Product` / `Offer` JSON-LD, Open Graph price tags); a per-retailer CSS-selector adapter as last resort. The crawler honours `robots.txt`, sends an identifying user agent, caches responses, and backs off on 429 / 503. Some retailers’ terms forbid scraping; those are API-only or manual-price entries.

**Alert rules**

- **Price drop in return window**: current price < purchase price by at least $2 or 3% → alert “Return and rebuy, or ask for a price adjustment” with the savings and days left.
- **Return reminder**: 7, 3 and 1 days before `return_by` for any item not marked kept.
- **Renewal reminder**: 30 and 7 days before a policy or subscription expiry.
- **Watchlist buy signal**: price within 3% of its 90-day low, or below the user’s target price → “Buy now”; a falling 14-day trend → “Wait”; known sale windows (e.g. Black Friday) ahead and no event deadline → “Wait for sale”. For event items, the advice also checks that delivery lands before the event date.

Alerts appear in the dashboard and the bell menu, and can optionally go out by email (SMTP) or web push.

## UI and screens

The UI is server-rendered by the same FastAPI app (Jinja2 templates + HTMX for partial updates + Alpine.js for small interactions + Tailwind CSS + Chart.js), so the whole product stays one Python codebase while still feeling app-like. It is a PWA, so it can be installed to a phone home screen.

**Responsive layout**

| Breakpoint | Navigation | Content grid |
| --- | --- | --- |
| Phone (< 640 px) | Bottom tab bar: Home, Purchases, Add (+), Plans, More | Single column; widgets stack, collapsibles closed by default |
| Tablet (640–1024 px) | Collapsible left rail (icons) | Two columns |
| Desktop (> 1024 px) | Full left sidebar with labels, user menu with Logout top right | Three-column dashboard |

**Screens**

| Screen | Key elements |
| --- | --- |
| Login | Email, password, remember me, “Create account” link |
| Onboarding wizard (5 steps) | 1 About you (name, DOB, phone, address, employer, profession) · 2 Hobbies (chip picker: movies, games, gym, sports, magazines, trekking, travel, custom) · 3 Shopping (household stores, apparel brands, other stores) · 4 Travel (airlines, places, countries, vacation style) · 5 Family (repeatable member cards: username, name, DOB, relationship, address same-as-mine toggle, “Invite to register” checkbox). Progress bar; each step saves on Next |
| Dashboard | Alert strip (returns, price drops, renewals), Deals for you ranked by expiry with member and interest tags, Upcoming plans, Spend by member × category chart with period filter |
| Purchases | Filterable list; collapsible “Return window” widget sorted by soonest `return_by` with price-drop badges; Add purchase (manual / upload receipt / paste link / import statement) |
| Receipt review | Image preview beside the parsed form; low-confidence fields highlighted; member picker; Confirm |
| Spend | By card, by category, by member; statement import history |
| Plans | Events timeline with purchase lists; Policies and subscriptions with expiry countdowns |
| Watchlist | Items and stores, sparkline of price history, Buy now / Wait advice, target price |
| Profile and family | Edit onboarding data; manage members and invites; Logout |

Mockups of seven screens (desktop dashboard and purchases, receipt review, and phone dashboard, login, onboarding and plans) are on the [HomeLedger UI mockups](https://claude.ai/artifact/BfYoFHxRmuE6SGntJ4DhWP) canvas, and as static HTML in [`mockups/`](mockups/index.html).

## Security and privacy

The app stores identity, address and spending data for a whole family, so it is built local-first and locked down by default.

- **Auth**: bcrypt (cost 12) password hashes; JWT access tokens signed HS256 with a secret from `.env`; refresh tokens stored hashed in Mongo and revoked on logout; login rate limit 5 attempts per minute per IP.
- **Authorization**: every query is scoped by `userId`; family members see only records tagged to them unless the owner grants household view.
- **Card data**: only card issuer, nickname and last 4 digits are kept; full card numbers found in OCR text or statements are masked before anything is stored.
- **At rest**: Mongo and Postgres volumes stay on the host; receipt files in GridFS; optional field-level encryption (Fernet) for DOB, phone and address.
- **Network**: only the web container publishes a port (8000); databases and Redis are on an internal Docker network with no host ports in production mode. Put a TLS reverse proxy (Caddy or Traefik) in front for any non-localhost use.
- **Uploads**: MIME and size checks (20 MB max), filenames discarded, PDFs opened read-only; links fetched by the worker only over http(s) to public addresses (blocks SSRF to private IP ranges).
- **Crawling etiquette**: robots.txt respected, per-domain rate limits, no logged-in scraping of retailer accounts.
- **Data rights**: export all data as JSON / CSV; delete account removes Mongo documents, Postgres rows and GridFS files.

## Project structure and implementation plan

The build is one repository, one Python package shared by the API and worker containers, delivered in six phases; each phase ends runnable with `docker compose up`.

**Stack**: Python 3.12, FastAPI, Pydantic v2, Motor (async Mongo), SQLAlchemy 2 async + asyncpg + Alembic, Celery 5 + Redis, httpx, Playwright, pytesseract + OpenCV + pdfplumber, Jinja2 + HTMX + Tailwind + Chart.js, pytest.

```
homeledger/
├─ docker-compose.yml        # web, worker-ocr, worker-crawl, beat, mongo, postgres, redis
├─ Dockerfile                # one image, role chosen by command
├─ .env.example
├─ alembic/                  # Postgres migrations
├─ app/
│  ├─ main.py                # FastAPI app, routers, OpenAPI tags
│  ├─ core/                  # config, security, deps, logging
│  ├─ db/                    # mongo.py, postgres.py, indexes.py
│  ├─ models/                # SQLAlchemy tables
│  ├─ schemas/               # Pydantic request/response + Mongo docs
│  ├─ api/v1/                # auth, users, family, dashboard, purchases,
│  │                         # receipts, statements, policies, events,
│  │                         # watchlist, alerts, meta
│  ├─ services/              # spend, deals, returns, advice, alerts
│  ├─ ingest/                # ocr.py, receipt_parser.py, food_parser.py,
│  │                         # statement_csv.py, statement_pdf.py
│  ├─ crawl/                 # fetcher.py (async pool), extractors/, adapters/
│  ├─ workers/               # celery_app.py, tasks_ocr.py, tasks_crawl.py, beat.py
│  └─ web/                   # templates/, static/ (UI pages)
├─ seed/                     # return policies, merchant categories, demo data
└─ tests/
```

**Phases**

1. **Foundation**: Compose stack, config, Mongo and Postgres connections, Alembic baseline, health and `/meta/routes`, Swagger tags.
2. **Identity**: register, login, logout, JWT refresh; onboarding wizard; family members and invite-to-register flow.
3. **Purchases**: manual purchase CRUD, Mongo `purchasehistory` + `spend_ledger` projection, return-window widget.
4. **Ingestion**: receipt upload / link, OCR worker, retail and food parsers, review-and-confirm screen; card CSV and PDF import with categorization and receipt matching.
5. **Monitoring**: tracked items, async crawler with per-domain limits, price observations, alert engine, watchlist advice, events with purchase lists, policies and renewals.
6. **Dashboard and polish**: deals feed ranked by expiry and interest match, spend charts by member and category, PWA manifest, mobile layout pass, seed demo data, tests.

**Run it** (after implementation)

```
cp .env.example .env
docker compose up --build
# UI:      http://localhost:8000
# Swagger: http://localhost:8000/docs
# Routes:  http://localhost:8000/api/v1/meta/routes
```

A `make demo` target will load a sample family, receipts and a statement so every screen has data on first launch.

## Open decisions

These choices have a default that the build will use unless you change them.

| Decision | Default | Alternative |
| --- | --- | --- |
| Frontend | Jinja2 + HTMX inside FastAPI (one Python codebase) | Separate React / Next.js SPA calling the same API |
| OCR engine | Local Tesseract + rules | Optional adapter: Azure Document Intelligence, AWS Textract, or an LLM for low-confidence receipts |
| Deal sources | Decided: retailer JSON-LD + user-supplied affiliate / product API keys, fetched by open-source crawlers (Scrapy, scrapy-playwright, extruct) in their own sandboxed container and shell; no direct retailer integration in the app | Paid price-history APIs (e.g. Keepa) |
| Family member access | Owner sees all; linked members see their own | Full shared household view for every adult |
| Notifications | In-app + optional SMTP email | Web push, SMS (Twilio) |
| Task queue | Celery + Redis | arq or Dramatiq (lighter) |

- [ ] Confirm frontend choice
- [ ] Confirm OCR stays local-only for v1
- [ ] List retailers to support first (adapters are per retailer)
- [ ] Approve mockups, then start Phase 1

|  |  |  |
| --- | --- | --- |
|  |  |  |
|  |  |  |
