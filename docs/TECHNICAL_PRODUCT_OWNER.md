# HomeLedger — Technical Product Owner Brief

> Purpose: the technical contract between product and engineering. It fixes architecture decisions, data ownership, API contracts, non-functional requirements and the Definition of Done. Read `PRODUCT_OWNER.md` for the *why*; read `TECHNICAL_IMPLEMENTATION.md` for the *how*.

| Field | Value |
| --- | --- |
| Last updated | 2026-12-18 |
| Runtime | Python 3.12, Docker Compose |
| Stores | MongoDB 7, PostgreSQL 16, Redis 7 |
| Design doc | https://claude.ai/artifact/WwwhAjrsnBo1523JBUierp |

---

## 1. System context

```
 Browser / PWA ─┐                         ┌─► MongoDB  (documents, GridFS)
 Integrators  ──┼─► web (FastAPI) ──┬─────┤
                │                   │     └─► PostgreSQL (ledger, time series)
                │                   ▼
                │                 Redis (broker, cache, crawl streams)
                │                   │                         ▲
                │       ┌───────────┴───────────┐             │ crawl:jobs / crawl:results
                │   worker-ocr             worker-crawl       │
                │   (CPU, processes)       (dispatcher) ──────┘
                │                                              │
                └── beat (scheduler)        ┌──────────────────┴──────────────┐
                                            │ crawler-sandbox (isolated)      │
                                            │ Scrapy · scrapy-playwright ·    │──► Retailer sites / APIs
                                            │ extruct · own shell, no DB creds│
                                            └─────────────────────────────────┘
```

Eight containers. Seven come from the **app image** (role chosen by command): `web`, `worker-ocr`, `worker-crawl`, `beat`, `mongo`, `postgres`, `redis`. The eighth, `crawler-sandbox`, is built from its **own image** with only open-source crawler tooling and no app code.

## 2. Architecture decision records (ADRs)

| ADR | Decision | Rationale | Consequence |
| --- | --- | --- | --- |
| 001 | **Polyglot persistence**: MongoDB for documents, PostgreSQL for relational / analytical data | Profiles, receipts and OCR output are nested and schema-flexible; spend rollups and price series need joins, constraints and fast `GROUP BY` | Purchases are dual-written (Mongo source of truth → Postgres `spend_ledger` projection); must stay consistent |
| 002 | **FastAPI + Pydantic v2**, async throughout (Motor, SQLAlchemy 2 async / asyncpg) | Native OpenAPI/Swagger, async I/O, typed contracts | No blocking calls in request handlers; CPU work goes to workers |
| 003 | **Server-rendered UI**: Jinja2 + HTMX + Alpine.js + Tailwind + Chart.js, PWA | One Python codebase; fast to build; responsive | Rich client interactions kept small; API stays usable by integrators |
| 004 | **Celery + Redis** for background jobs; **Celery beat** for schedules | Mature, supports separate queues and prefork process pools | Two queues: `ocr` (CPU) and `crawl` (I/O) with separate workers |
| 005 | **Crawler concurrency** (inside the sandbox): Scrapy's Twisted reactor with `CONCURRENT_REQUESTS=64`, `CONCURRENT_REQUESTS_PER_DOMAIN=2`, AutoThrottle; scrapy-playwright (4 contexts) for JS pages; N spider processes in parallel, one per job batch | Price checks are I/O-bound; per-domain limits protect retailers; process-level parallelism isolates spider crashes | Dispatcher (`worker-crawl`) only enqueues and ingests; all fetching happens in the sandbox |
| 010 | **Crawler isolation, no direct integrations**: deal and price data come only from retailer JSON-LD and user-supplied affiliate / product API keys, fetched by open-source crawlers in a separate `crawler-sandbox` container that runs them from its own shell. Contract = two Redis streams (`crawl:jobs`, `crawl:results`) carrying versioned JSON | Keeps third-party scraping code and outbound internet traffic away from app code, databases and secrets; crawlers can be swapped or upgraded without app changes | Sandbox has no DB credentials, read-only root FS, non-root user, egress-only network, CPU/memory limits; the app validates every result against a JSON schema before storing |
| 006 | **OCR local-only** in v1 (Tesseract + OpenCV + pdfplumber), pluggable `OcrEngine` interface | Privacy; no external cost | Lower accuracy on poor receipts → mandatory review screen |
| 007 | **JWT auth**: 15-min access, 7-day refresh (httpOnly cookie for web, body for API), refresh tokens hashed & revocable | Stateless API + safe logout | Token revocation list in Mongo |
| 008 | **Work distribution** via Postgres `FOR UPDATE SKIP LOCKED` on `tracked_items.next_check_at` | Lets N crawler replicas share work without double-checking | Postgres is the crawl schedule's source of truth |
| 009 | **Card data minimisation**: store issuer, nickname, last 4 only; mask PAN patterns in OCR / statement text before persistence | Reduce breach impact; avoid PCI scope | Matching relies on last 4 + amount + date |

## 3. Data ownership

| Entity | Owner store | Written by | Read by |
| --- | --- | --- | --- |
| User profile, preferences, family | Mongo `users` | web | web, deal matcher |
| Refresh tokens, invites | Mongo `auth_tokens`, `invites` | web | web |
| Purchase (header + items / food items) | Mongo `purchasehistory` | web (on confirm) | web |
| Receipt file + OCR result | Mongo GridFS + `receipts` | web (upload), worker-ocr (parse) | web (review) |
| Deals | Mongo `deals` (TTL) | worker-crawl (from validated sandbox results) | web dashboard |
| Crawl jobs / results | Redis streams `crawl:jobs`, `crawl:results` | worker-crawl / crawler-sandbox | crawler-sandbox / worker-crawl |
| Spend lines | Postgres `spend_ledger` | web (purchase confirm), worker-ocr (statement import) | dashboard, spend pages |
| Card statements / transactions | Postgres `card_statements`, `card_transactions` | worker-ocr | spend pages |
| Tracked items, price observations | Postgres `tracked_items`, `price_observations` | web (create), worker-crawl (observe) | web, alert engine |
| Events, event items, policies | Postgres `events`, `event_items`, `policies` | web | web, alert engine |
| Alerts | Postgres `alerts` | alert engine (worker) | web |

**Consistency rule (ADR-001):** confirming a purchase writes Mongo first, then Postgres `spend_ledger` rows keyed by `(purchase_id, line_no)`. On Postgres failure the request fails and a compensating delete removes the Mongo doc; a nightly reconciler (`reconcile_spend_ledger`) re-projects any purchase missing ledger rows.

## 4. API contract

- Base path `/api/v1`; JSON; UTF-8; ISO-8601 dates (UTC in storage, user timezone in UI).
- Money: `Decimal` serialised as string with 2 dp (`"629.99"`); currency field default `USD`.
- IDs: Mongo `ObjectId` as 24-char hex strings; Postgres `UUID` v4.
- Pagination: `?limit=50&cursor=<opaque>` → `{ items, next_cursor }`.
- Errors: RFC 7807 problem JSON `{ type, title, status, detail, errors[] }`.
- Long-running work returns `202 { job_id }`; status at `GET /jobs/{id}`; live updates over SSE `GET /stream`.
- Versioning: breaking changes → `/api/v2`; additive changes allowed in v1.
- Docs: `/docs` (Swagger UI), `/redoc`, `/openapi.json`, `/api/v1/meta/routes` (flat list: method, path, tag, summary).

| Tag | Endpoints |
| --- | --- |
| Auth | `POST /auth/register`, `/auth/login`, `/auth/refresh`, `/auth/logout` |
| Users | `GET/PUT /users/me`, `PUT /users/me/onboarding/{step}` |
| Family | `GET/POST /family`, `PUT/DELETE /family/{memberId}`, `POST /family/{memberId}/invite`, `POST /auth/register?invite=` |
| Dashboard | `GET /dashboard/summary`, `/dashboard/deals`, `/dashboard/spend?group=member,category&from&to` |
| Purchases | `GET/POST /purchases`, `GET/PUT/DELETE /purchases/{id}`, `GET /purchases/returns?within=30d`, `POST /purchases/{id}/kept` |
| Receipts | `POST /receipts/upload`, `POST /receipts/link`, `GET /receipts/{id}`, `POST /receipts/{id}/confirm` |
| Statements | `POST /statements/upload`, `GET /statements`, `GET /spend/cards` |
| Policies | `GET/POST /policies`, `PUT/DELETE /policies/{id}` |
| Events | `GET/POST /events`, `PUT/DELETE /events/{id}`, `POST /events/{id}/items` |
| Watchlist | `GET/POST /watchlist`, `DELETE /watchlist/{id}`, `GET /watchlist/{id}/prices`, `GET /watchlist/{id}/advice` |
| Alerts | `GET /alerts`, `POST /alerts/{id}/dismiss` |
| Jobs / Meta | `GET /jobs/{id}`, `GET /stream`, `GET /health`, `GET /meta/routes` |

## 5. Non-functional requirements

| Area | Requirement |
| --- | --- |
| Performance | p95 API latency ≤ 300 ms for reads, ≤ 800 ms for writes (excluding async jobs) on a 4-core / 8 GB host with 50k purchases |
| Dashboard | First meaningful paint ≤ 2 s on mid-range phone over 4G |
| OCR | ≤ 30 s per 1-page receipt; throughput scales with CPU cores |
| Crawl | ≥ 500 tracked items checked per hour per crawler replica, respecting per-domain limits |
| Availability | Single-host deployment; containers `restart: unless-stopped`; health checks on all services |
| Data durability | Named volumes; `make backup` dumps Mongo (`mongodump`) and Postgres (`pg_dump`) nightly, 14-day retention |
| Security | OWASP ASVS L1; bcrypt cost 12; rate limits; receipt links fetched only by the sandbox (public IPs, 2 MB cap); uploads ≤ 20 MB, MIME-sniffed |
| Privacy | No PAN storage; optional Fernet field encryption for DOB, phone, address; full export and delete |
| Accessibility | WCAG 2.1 AA; touch targets ≥ 44 px; keyboard reachable |
| Responsiveness | Phone < 640 px (bottom tabs), tablet 640–1024 px (rail), desktop > 1024 px (sidebar) |
| Observability | Structured JSON logs with request id; `/metrics` Prometheus endpoint; job success/failure counters |
| Crawling ethics | Honour robots.txt (`ROBOTSTXT_OBEY=True`); identifying UA; AutoThrottle + backoff on 429/503; no logged-in scraping |
| Crawler isolation | Sandbox container: no app code, no DB credentials, read-only FS, non-root, `cap_drop: ALL`, `no-new-privileges`, 1 CPU / 2 GB limit, only Redis + internet egress reachable |

## 6. Integrations

| Integration | Mode | Notes |
| --- | --- | --- |
| Retailer product pages | **Indirect only**: Scrapy spiders in `crawler-sandbox` parse schema.org `Product`/`Offer` JSON-LD (extruct) → OpenGraph price tags | No retailer-specific code in the app; per-domain spider settings live in the sandbox image; disable per domain |
| Retailer / affiliate product APIs | **Indirect only**: user-supplied keys mounted into the sandbox as Docker secrets; called by sandbox spiders | Preferred over page parsing where a key exists; keys never stored in app databases |
| Crawl contract | Redis streams, JSON schema `crawl-job.v1`, `crawl-result.v1` | Results failing schema validation are dropped and counted |
| Card statements | CSV (issuer profiles + manual mapper), PDF (pdfplumber) | Issuer profiles versioned in `seed/` |
| Email (alerts) | SMTP, optional | Off by default |
| OCR adapter (future) | `OcrEngine` interface | Cloud engines behind feature flag |

## 7. Risks and mitigations

| Risk | Likelihood | Impact | Mitigation |
| --- | --- | --- | --- |
| Retailer anti-bot / layout changes break price checks | High | Medium | JSON-LD and API keys only; spider health metrics; auto-disable after 5 consecutive failures + alert |
| Compromised or buggy crawler dependency | Low | High | Sandbox isolation (ADR-010), pinned versions, image scan, schema-validated results |
| OCR misreads | Medium | Medium | Review-and-confirm; totals validation; confidence highlighting |
| Mongo ↔ Postgres drift | Low | High | Compensating delete + nightly reconciler + integrity test |
| Scope creep (bank linking, native apps) | Medium | Medium | Explicitly out of v1 |
| PII exposure | Low | High | Local-first, encryption option, no ports for DBs in prod profile |

## 8. Definition of Ready (story)

- Acceptance criteria written (Given/When/Then) and linked to an epic in `PRODUCT_OWNER.md`.
- API endpoint(s) and data entities named; any new field added to this brief's data ownership table.
- UI state covered by a mockup or explicit note.

## 9. Definition of Done (story)

- [ ] Code merged to `main` via PR with one approval; CI green
- [ ] Unit tests for service logic; API tests for each endpoint touched; coverage ≥ 80% on changed modules
- [ ] OpenAPI schema updated (summary, description, examples, response models)
- [ ] Alembic migration and Mongo index changes included and reversible
- [ ] Works at 390 px, 768 px and 1280 px widths; keyboard and screen-reader checked
- [ ] Logs carry request id; no PII or tokens logged
- [ ] Acceptance criteria demoed with seed data

## 10. Environments

| Env | How | Notes |
| --- | --- | --- |
| Local dev | `docker compose up` + `--profile dev` (DB ports exposed, hot reload) | Seed with `make demo` |
| Test / CI | GitHub Actions, service containers for Mongo, Postgres, Redis | `pytest -n auto` |
| Home prod | `docker compose --profile prod up -d` behind Caddy TLS | DB ports not published |

## 11. Implementation status

### v0.3.0 (Dec 22, 2026)

| Feature | Where | Notes |
| --- | --- | --- |
| Totals check and repair | `app/ingest/totals.py`, `purchases.build_purchase` | Items vs subtotal, subtotal − coupons + tax + tip vs total, tax rate plausibility, paid vs total. OCR repair of one missing/misread figure (missing tax or total, misread subtotal, cash tendered). Multi-line tax (state + city) and taxable flags (`T`/`N`). Stored per purchase as `checks`, `totals_status`, `tax_rate`. |
| Tax and coupon split | `totals.allocate` | Largest-remainder split exact to the cent; each item gets `tax`, `alloc_discount`, `net`; spend ledger uses `net`, so member/category spend includes tax. |
| Card match both ways | `purchases.match_card_txn`, `statements._match` | ±1¢, ±3 days, same card or none; matching a later receipt removes the statement's own ledger row (no double count). |
| Returnable now | `market.returnable_now`, `/returns/open` | In the household time zone (`APP_TIMEZONE`); every purchase line in its window is tracked, linked or not. |
| Cheaper elsewhere | `market.py`, `matching.py`, sandbox `market` spider, `market_offers` | Active users only; hourly dispatch; identical = UPC/GTIN or model number or same-store SKU; similar = title overlap with brand/size/model guards. Identical and cheaper raises `price_match` once per store and price. |
| Email/SMS | `notify.py`, `notifications` outbox | SMTP and Twilio, log-only when unset; idempotent per (user, channel, key); per-user switches; urgent kinds by SMS. Alerts emailed within 5 min; daily digest at `digest_hour`, weekly on `weekly_day`; return reminders 7, 2, 1 days and the last day. |
| Incoming payments | `incoming.py`, `incoming_payments`, `incoming_cycles`, `/payments` | Monthly/quarterly/yearly, clamped to month end. Check on/after the due date, daily for `payment_followup_days` (7), then `overdue` (red Due on dashboard and table) + alert. Replies: signed email links (GET shows, POST confirms), IMAP replies (`[HL-CODE]`), Twilio webhook (signature verified), provider webhook (shared secret). |

Deviation: SMS replies need a public URL for Twilio's webhook; on a home server without one, use the email links or the web page.

### v0.2.0

Last updated: 2026-12-18. All MVP epics (E1–E11) are implemented and covered by tests.

| Epic | Status | Notes |
| --- | --- | --- |
| E1 Identity & onboarding | Done | Username **or** email login; bcrypt; JWT access (15 min) + rotating refresh (7 d) in httpOnly cookies or bearer; per-IP login rate limit; 5-step onboarding with resume |
| E2 Family | Done | Members embedded in `users.family[]`; one-time invite links (7 d) link a new account to the member |
| E3 Purchases | Done | Retail and food; computed totals, categories, return window; dual-write to `spend_ledger` with compensation + nightly reconcile |
| E4 Receipts | Done | Image/PDF/HTML upload, magic-byte sniffing, Tesseract OCR (local), retail + restaurant parser with confidences, review-and-confirm |
| E5 Return window | Done | Collapsible widget, live price vs paid, Mark kept, reminders 7/3/1 d |
| E6 Statements | Done | CSV (header detection, sign normalisation) and PDF; dedupe hash; learned per-user category rules; receipt matching avoids double counting |
| E7 Price monitoring | Done | Dispatcher (SKIP LOCKED leases) → Redis stream → **crawler sandbox** (Scrapy, own shell) → validated results → price observations + alerts |
| E8 Events & watchlist | Done | Event purchase lists with tracked links; watchlist with target price, manual price log, advice engine |
| E9 Policies | Done | Insurance and subscriptions, annualised cost, renewal reminders 30/7 d |
| E10 Dashboard | Done | Alerts, KPIs, deal ranking (plans > watchlist > preferred store > travel > hobby), plans, spend by member × category |
| E11 Platform | Done | 9-service Compose stack, Swagger with bearer Authorize, `/meta/routes`, responsive UI (sidebar / rail / bottom tabs), self-hosted assets |
| Admin | Done | `app_config` (return policies, merchant categories, crawl intervals, price-drop thresholds, reminder days, deal feeds, flags) + user management + audit log |

**Accounts seeded by `migrate` (idempotent):** `admin`/`admin` (admin role, must change password) and `test`/`test` (demo household). Controlled by `SEED_ADMIN`, `SEED_TEST_USER`, `SEED_DEMO_DATA`.

**Deviations from the original design**

| Design said | Implemented | Why |
| --- | --- | --- |
| SSE stream at `/stream` | HTMX polling (`hx-trigger="every 2s"` on receipt status, 60 s alert badge) | Simpler, no long-lived connections; same UX for these flows |
| Separate `repositories/` layer | Data access lives in `services/` per domain | Fewer files at this size; routers still never touch databases |
| Retailer CSS adapters | Structured data (JSON-LD, microdata, OpenGraph) + user API keys only | Matches ADR-010 (no direct integrations); items without structured prices fall back to manual price logging |
| Fonts/HTMX from CDN | Self-hosted under `app/web/static` | Works offline and leaks no browsing data |
