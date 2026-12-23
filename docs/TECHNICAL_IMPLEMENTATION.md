# HomeLedger — Technical Implementation Guide (Engineering)

> Audience: engineers (and AI coding agents) building HomeLedger. This is the "how": setup, layout, schemas, patterns, coding rules and the phased task list. Product intent is in `PRODUCT_OWNER.md`; contracts and NFRs are in `TECHNICAL_PRODUCT_OWNER.md`. When this guide and the TPO brief disagree, the TPO brief wins — raise a PR to fix this guide.

Last updated: 2026-12-18

---

## 1. Quick start

```bash
git clone <repo> homeledger && cd homeledger
cp .env.example .env            # set SECRET_KEY, DB passwords
docker compose --profile dev up --build
make migrate                    # alembic upgrade head + mongo indexes
make demo                       # optional seed: family, receipts, statement

# UI       http://localhost:8000
# Swagger  http://localhost:8000/docs
# Routes   http://localhost:8000/api/v1/meta/routes
```

Prerequisites: Docker 24+, Docker Compose v2, GNU make. Local (non-Docker) dev: Python 3.12, `uv` or `pip`, Tesseract 5 (`apt install tesseract-ocr`), `playwright install chromium`.

## 2. Tech stack (pinned majors)

| Layer | Library |
| --- | --- |
| API | FastAPI 0.11x, Uvicorn, Pydantic v2, pydantic-settings |
| Mongo | Motor 3 (async), GridFS via `AsyncIOMotorGridFSBucket` |
| Postgres | SQLAlchemy 2 async, asyncpg, Alembic |
| Jobs | Celery 5, Redis 7, celery beat |
| Auth | python-jose (JWT), passlib[bcrypt] |
| OCR | pytesseract, opencv-python-headless, pdfplumber, pdf2image, pillow-heif |
| Crawl dispatcher (app) | redis-py streams, jsonschema |
| Crawler sandbox (separate image) | Scrapy 2, scrapy-playwright, extruct, Playwright Chromium — open-source only |
| UI | Jinja2, HTMX 2, Alpine.js 3, Tailwind CSS (standalone CLI), Chart.js 4 |
| Quality | pytest, pytest-asyncio, pytest-xdist, httpx test client, respx, mongomock-motor / testcontainers, ruff, mypy, pre-commit |

## 3. Repository layout

```
homeledger/
├─ docker-compose.yml
├─ Dockerfile
├─ Makefile
├─ .env.example
├─ pyproject.toml
├─ alembic/
│  └─ versions/
├─ app/
│  ├─ main.py                 # create_app(): routers, middleware, OpenAPI tags, static, templates
│  ├─ core/
│  │  ├─ config.py            # Settings (pydantic-settings)
│  │  ├─ security.py          # hashing, JWT encode/decode, token revocation
│  │  ├─ deps.py              # get_current_user, get_mongo, get_pg_session
│  │  ├─ errors.py            # problem+json handlers
│  │  └─ logging.py           # JSON logs, request-id middleware
│  ├─ db/
│  │  ├─ mongo.py             # client lifecycle, collections accessor
│  │  ├─ postgres.py          # async engine, sessionmaker
│  │  └─ indexes.py           # ensure_mongo_indexes()
│  ├─ models/                 # SQLAlchemy ORM tables (Postgres)
│  ├─ schemas/                # Pydantic models: requests, responses, Mongo docs
│  ├─ repositories/           # data access only: users_repo, purchases_repo, ledger_repo …
│  ├─ services/               # business logic: purchases, spend, returns, deals, advice, alerts
│  ├─ api/v1/                 # routers: one file per tag
│  ├─ ingest/
│  │  ├─ ocr.py               # OcrEngine protocol + TesseractEngine
│  │  ├─ preprocess.py        # OpenCV deskew/threshold
│  │  ├─ receipt_parser.py    # retail extraction
│  │  ├─ food_parser.py       # restaurant extraction
│  │  ├─ classify.py          # retail vs restaurant
│  │  ├─ statement_csv.py
│  │  ├─ statement_pdf.py
│  │  └─ pan_mask.py          # card-number masking
│  ├─ crawl/
│  │  ├─ dispatcher.py        # claim due items → XADD crawl:jobs
│  │  ├─ ingest.py            # XREADGROUP crawl:results → validate → store
│  │  └─ contracts/           # crawl-job.v1.json, crawl-result.v1.json (JSON Schema)
│  ├─ workers/
│  │  ├─ celery_app.py
│  │  ├─ tasks_ocr.py
│  │  ├─ tasks_crawl.py
│  │  ├─ tasks_alerts.py
│  │  └─ schedule.py          # beat schedule
│  └─ web/
│     ├─ routes.py            # HTML page routes (HTMX)
│     ├─ templates/           # base.html, partials/, pages/
│     └─ static/              # css, js, icons, manifest.webmanifest, sw.js
├─ crawler_sandbox/           # SEPARATE image; no imports from app/
│  ├─ Dockerfile
│  ├─ entrypoint.sh            # shell loop: read jobs → run spiders → publish results
│  ├─ runner.py                # stream consumer; spawns `scrapy crawl` subprocesses
│  ├─ scrapy.cfg
│  └─ hlcrawl/
│     ├─ settings.py           # robots, AutoThrottle, concurrency, UA
│     ├─ spiders/price.py      # JSON-LD / OpenGraph price spider
│     ├─ spiders/api_price.py  # affiliate / product API spider (user keys)
│     ├─ spiders/deals.py      # deal feed spider
│     ├─ spiders/receipt_link.py # fetch user-supplied e-receipt URL (public IPs only)
│     └─ pipelines.py          # normalise → result JSON → Redis stream
├─ seed/                      # return_policies.csv, merchant_rules.csv, issuer_profiles/, demo/
└─ tests/
   ├─ unit/  ├─ api/  ├─ ingest/fixtures/  └─ crawl/fixtures/
```

**Layering rule:** `api` → `services` → `repositories` → `db`. Routers never touch Motor / SQLAlchemy directly; services never import FastAPI.

## 4. Configuration

All config via environment (`app/core/config.py`):

| Variable | Default | Notes |
| --- | --- | --- |
| `SECRET_KEY` | — (required) | ≥ 32 random bytes |
| `MONGO_URI` | `mongodb://mongo:27017/homeledger` | |
| `POSTGRES_DSN` | `postgresql+asyncpg://hl:hl@postgres:5432/homeledger` | |
| `REDIS_URL` | `redis://redis:6379/0` | broker + cache |
| `ACCESS_TOKEN_MIN` / `REFRESH_TOKEN_DAYS` | 15 / 7 | |
| `CRAWL_BATCH_SIZE` | 200 | items per dispatched job batch |
| `SANDBOX_CONCURRENT_REQUESTS` / `SANDBOX_PER_DOMAIN` | 64 / 2 | read by the sandbox only |
| `SANDBOX_SPIDER_PROCS` | 4 | parallel `scrapy crawl` processes |
| `SANDBOX_PLAYWRIGHT_CONTEXTS` | 4 | 0 disables JS rendering |
| Retailer API keys | — | Docker secrets mounted **only** into `crawler-sandbox` (`/run/secrets/retailer_keys.json`) |
| `OCR_ENGINE` | `tesseract` | `azure`, `textract`, `llm` reserved |
| `FIELD_ENCRYPTION_KEY` | empty | Fernet key enables PII field encryption |
| `SMTP_*` | empty | email alerts off when empty |
| `MAX_UPLOAD_MB` | 20 | |

## 5. Docker

### 5.1 Dockerfile (single image)

```dockerfile
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
      tesseract-ocr poppler-utils libgl1 libglib2.0-0 curl && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY pyproject.toml ./
RUN pip install --no-cache-dir . && playwright install --with-deps chromium
COPY . .
RUN useradd -m app && chown -R app /srv
USER app
EXPOSE 8000
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
```

### 5.2 docker-compose.yml (essentials)

```yaml
x-app: &app
  build: .
  env_file: .env
  depends_on:
    mongo: { condition: service_healthy }
    postgres: { condition: service_healthy }
    redis: { condition: service_healthy }
  restart: unless-stopped

services:
  web:
    <<: *app
    ports: ["8000:8000"]
    healthcheck: { test: ["CMD", "curl", "-f", "http://localhost:8000/api/v1/health"], interval: 15s }
  worker-ocr:
    <<: *app
    command: celery -A app.workers.celery_app worker -Q ocr --pool=prefork --concurrency=${OCR_PROCS:-2} -n ocr@%h
  worker-crawl:                       # dispatcher + result ingester; never calls retailers
    <<: *app
    command: celery -A app.workers.celery_app worker -Q crawl --pool=threads --concurrency=4 -n crawl@%h
  crawler-sandbox:                    # open-source crawlers, own image, own shell
    build: ./crawler_sandbox
    environment:
      REDIS_URL: redis://redis:6379/1   # only crawl streams live in db 1
    secrets: [retailer_keys]
    read_only: true
    tmpfs: [/tmp]
    user: "10001:10001"
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    deploy: { resources: { limits: { cpus: "1.0", memory: 2g } } }
    networks: [crawl_net, egress]
    restart: unless-stopped
  beat:
    <<: *app
    command: celery -A app.workers.celery_app beat -l info
  mongo:
    image: mongo:7
    volumes: [mongo_data:/data/db]
    healthcheck: { test: ["CMD", "mongosh", "--quiet", "--eval", "db.adminCommand('ping')"], interval: 10s }
  postgres:
    image: postgres:16
    environment: { POSTGRES_USER: hl, POSTGRES_PASSWORD: hl, POSTGRES_DB: homeledger }
    volumes: [pg_data:/var/lib/postgresql/data]
    healthcheck: { test: ["CMD", "pg_isready", "-U", "hl"], interval: 10s }
  redis:
    image: redis:7
    healthcheck: { test: ["CMD", "redis-cli", "ping"], interval: 10s }
    networks: [default, crawl_net]

networks:
  crawl_net: { internal: true }       # sandbox ↔ redis only
  egress: {}                          # sandbox → internet
secrets:
  retailer_keys: { file: ./secrets/retailer_keys.json }
volumes: { mongo_data: {}, pg_data: {} }
```

Dev profile (`docker-compose.override.yml`): mounts `./app`, runs uvicorn `--reload`, publishes 27017 / 5432 / 6379. Prod profile: no DB ports, Caddy in front for TLS.

> `crawler-sandbox` is on `crawl_net` (internal, reaches only Redis) and `egress` (internet). It is **not** on the default network, so it cannot reach Mongo, Postgres or `web`. Scale crawling with `docker compose up --scale crawler-sandbox=N`; Redis consumer groups split jobs between replicas.

### 5.3 crawler_sandbox/Dockerfile

```dockerfile
FROM python:3.12-slim
RUN pip install --no-cache-dir "scrapy==2.*" scrapy-playwright extruct redis jsonschema \
 && playwright install --with-deps chromium
RUN useradd -u 10001 -m crawler
WORKDIR /opt/crawler
COPY . .
USER crawler
ENTRYPOINT ["/bin/sh", "/opt/crawler/entrypoint.sh"]
```

The sandbox image never copies `app/` and has no database drivers installed.

## 6. Data layer

### 6.1 MongoDB collections

```python
# app/schemas/user.py (abridged)
class Address(BaseModel):
    line1: str
    line2: str | None = None
    city: str
    state: str
    postal_code: str
    country: str = "US"


class FamilyMember(BaseModel):
    member_id: str = Field(default_factory=lambda: str(ObjectId()))
    username: str
    name: str
    dob: date | None = None
    relationship: Literal["spouse", "partner", "son", "daughter", "parent", "sibling", "other"]
    address_same_as_owner: bool = True
    address: Address | None = None
    linked_user_id: str | None = None


class UserDoc(BaseModel):
    user_id: str  # == str(_id)
    auth: AuthInfo  # email (unique), password_hash, created_at
    name: str
    dob: date | None
    phone: str | None
    address: Address | None
    employer: str | None
    profession: str | None
    hobbies: list[str] = []  # movies, games, gym, sports, magazines, trekking, travel, custom
    shopping_prefs: ShoppingPrefs  # household_stores[], apparel_brands[], other_stores[]
    travel_prefs: TravelPrefs  # airlines[], places[], countries[], vacation_styles[]
    family: list[FamilyMember] = []
    onboarding_step: int = 1  # 1..5, 6 = complete
```

```python
# app/schemas/purchase.py (abridged)
class LineItem(BaseModel):
    line_no: int
    name: str
    sku: str | None = None
    item_number: str | None = None
    qty: Decimal = Decimal(1)
    unit_price: Decimal
    discount: Decimal = Decimal(0)
    paid: Decimal
    category: str | None = None
    member_id: str | None = None


class FoodItem(BaseModel):
    line_no: int
    dish: str
    qty: int = 1
    serves: int | None = None
    unit_price: Decimal
    paid: Decimal


class PurchaseDoc(BaseModel):
    user_id: str
    owner_member_id: str | None  # None = the user themself; "household" allowed
    kind: Literal["retail", "food"]
    store: str
    location: str | None
    purchased_at: datetime
    payment_mode: Literal["card", "cash", "wallet", "gift_card", "other"]
    card_last4: str | None = None
    items: list[LineItem] = []
    food_items: list[FoodItem] = []
    subtotal: Decimal
    tax: Decimal
    discount_total: Decimal
    tip: Decimal = Decimal(0)
    total: Decimal
    paid: Decimal
    currency: str = "USD"
    return_by: date | None = None
    kept: bool = False
    source: Literal["manual", "receipt", "link", "statement"]
    receipt_id: str | None = None
```

Money is stored in Mongo as `Decimal128` (use a Pydantic serializer); never `float`.

**Indexes** (`app/db/indexes.py`, run at startup and by `make migrate`):

| Collection | Index |
| --- | --- |
| `users` | `{auth.email: 1}` unique; `{family.linked_user_id: 1}` sparse |
| `purchasehistory` | `{user_id: 1, purchased_at: -1}`; `{user_id: 1, owner_member_id: 1}`; `{user_id: 1, return_by: 1, kept: 1}`; `{items.sku: 1}` |
| `receipts` | `{user_id: 1, status: 1, created_at: -1}` |
| `deals` | `{expires_at: 1}` TTL `expireAfterSeconds: 0`; text `{title, tags}` |
| `auth_tokens` | `{token_hash: 1}` unique; `{expires_at: 1}` TTL |
| `invites` | `{token_hash: 1}` unique; `{expires_at: 1}` TTL |

### 6.2 PostgreSQL schema (Alembic baseline, abridged)

```sql
CREATE TABLE spend_ledger (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id       text NOT NULL,
  member_id     text,
  source        text NOT NULL CHECK (source IN ('purchase','statement')),
  source_ref    text NOT NULL,              -- purchase _id or card_transaction id
  line_no       int  NOT NULL DEFAULT 0,
  txn_date      date NOT NULL,
  merchant      text NOT NULL,
  category      text NOT NULL,
  amount        numeric(12,2) NOT NULL,
  card_last4    char(4),
  UNIQUE (source, source_ref, line_no)
);
CREATE INDEX ON spend_ledger (user_id, member_id, txn_date);
CREATE INDEX ON spend_ledger USING brin (txn_date);

CREATE TABLE card_statements (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id text NOT NULL,
  issuer text, card_last4 char(4), period_start date, period_end date,
  file_id text, imported_at timestamptz DEFAULT now());

CREATE TABLE card_transactions (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), statement_id uuid REFERENCES card_statements ON DELETE CASCADE,
  user_id text NOT NULL, card_last4 char(4), txn_date date NOT NULL, merchant text NOT NULL,
  amount numeric(12,2) NOT NULL, category text, matched_purchase_id text,
  dedupe_hash text NOT NULL, UNIQUE (user_id, dedupe_hash));

CREATE TABLE tracked_items (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id text NOT NULL, member_id text,
  kind text NOT NULL CHECK (kind IN ('return','watch','event')),
  title text NOT NULL, url text, retailer_domain text,
  baseline_price numeric(12,2), target_price numeric(12,2),
  purchase_id text, event_id uuid, return_by date,
  active boolean NOT NULL DEFAULT true,
  next_check_at timestamptz NOT NULL DEFAULT now(),
  consecutive_failures int NOT NULL DEFAULT 0);
CREATE INDEX ON tracked_items (active, next_check_at);

CREATE TABLE price_observations (
  tracked_item_id uuid NOT NULL REFERENCES tracked_items ON DELETE CASCADE,
  observed_at timestamptz NOT NULL, price numeric(12,2), in_stock boolean, source text,
  PRIMARY KEY (tracked_item_id, observed_at)
) PARTITION BY RANGE (observed_at);   -- monthly partitions created by a beat task

CREATE TABLE events (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id text NOT NULL,
  title text NOT NULL, kind text NOT NULL, event_date date NOT NULL, member_ids text[] DEFAULT '{}', notes text);
CREATE TABLE event_items (id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  event_id uuid REFERENCES events ON DELETE CASCADE, title text NOT NULL, budget numeric(12,2),
  tracked_item_id uuid REFERENCES tracked_items);

CREATE TABLE policies (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id text NOT NULL,
  kind text NOT NULL CHECK (kind IN ('personal','home','auto','rental','travel','subscription')),
  provider text NOT NULL, name text, premium numeric(12,2), cycle text,
  start_date date, expiry_date date NOT NULL, auto_renew boolean DEFAULT false, member_ids text[] DEFAULT '{}');
CREATE INDEX ON policies (user_id, expiry_date);

CREATE TABLE alerts (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id text NOT NULL,
  kind text NOT NULL, ref_id text NOT NULL, title text NOT NULL, body text,
  due_at timestamptz, status text NOT NULL DEFAULT 'open', created_at timestamptz DEFAULT now(),
  UNIQUE (user_id, kind, ref_id, due_at));
CREATE INDEX ON alerts (user_id, status, due_at);
```

The `UNIQUE` on `alerts` makes alert creation idempotent (`INSERT … ON CONFLICT DO NOTHING`).

### 6.3 Dual-write pattern (purchase confirm)

```python
# app/services/purchases.py
async def confirm_purchase(user: User, data: PurchaseCreate) -> PurchaseOut:
    doc = build_purchase_doc(user, data)  # computes return_by, categories
    purchase_id = await purchases_repo.insert(doc)  # 1. Mongo (source of truth)
    try:
        async with pg_session.begin():
            await ledger_repo.upsert_lines(purchase_id, doc)  # 2. Postgres projection
            if doc.return_by and has_tracked_url(doc):
                await tracked_repo.create_return_items(purchase_id, doc)
    except Exception:
        await purchases_repo.delete(purchase_id)  # compensate
        raise
    return to_out(doc, purchase_id)
```

Updates and deletes follow the same order; `reconcile_spend_ledger` (beat, 02:00) re-projects any purchase whose ledger rows are missing or stale (compare `updated_at`).

## 7. Auth and authorization

- Passwords: `passlib` bcrypt, cost 12; min length 10.
- Access JWT claims: `sub` (user_id), `exp`, `iat`, `jti`, `typ: "access"`. HS256 with `SECRET_KEY`.
- Refresh token: random 32 bytes, stored as SHA-256 in `auth_tokens`; rotated on every refresh; logout deletes it.
- Web UI keeps both tokens in `httpOnly; Secure; SameSite=Lax` cookies; HTMX requests carry them automatically; CSRF double-submit token on all state-changing form posts.
- `get_current_user` dependency resolves the user; **every repository method takes `user_id` and filters by it** — no exceptions.
- Linked family members: queries for member accounts filter `owner_member_id == member_id` on the owner's data, read-only, unless the owner enables household view.
- Rate limit: `slowapi` (Redis backend) 5/min on `/auth/login`, 60/min default.

## 8. Ingestion pipeline

### 8.1 Flow

```
POST /receipts/upload ─► GridFS put ─► receipts{status:"queued"} ─► celery ocr.parse_receipt(receipt_id)
      ◄─ 202 {job_id}                                                   │
worker-ocr: load → preprocess → ocr/text-layer → classify → extract → validate → mask PAN
            → receipts{status:"parsed", parsed:{…}, confidence} ─► SSE "receipt.parsed"
UI review → POST /receipts/{id}/confirm ─► services.purchases.confirm_purchase()
```

### 8.2 Rules

- **Never** run OCR in the web process.
- PDFs: try `pdfplumber` text first; if < 20 characters per page, rasterise with `pdf2image` at 300 dpi and OCR.
- Images: `pillow-heif` for HEIC; OpenCV pipeline: grayscale → deskew (minAreaRect on text contours) → `adaptiveThreshold` → median blur 3.
- Tesseract: `--oem 1 --psm 4`, `image_to_data` to keep per-word confidence.
- Links: the app does **not** fetch them. A `receipt_link` job goes to `crawl:jobs`; the sandbox's `receipt_link` spider (public URLs only, 2 MB cap) returns the page HTML on `crawl:results`; the ingester stores it in GridFS and queues `ocr.parse_receipt`, which parses the HTML e-receipt from the DOM (no OCR).
- Every extracted field carries `confidence` (0–1); fields < 0.7 are highlighted in review.
- Run `pan_mask.mask()` on all raw text before persisting: replace `\b(?:\d[ -]?){13,19}\b` passing Luhn with `•••• last4`.

### 8.3 Extraction heuristics (receipt_parser.py)

| Field | Strategy |
| --- | --- |
| Store | First 3 non-empty lines; fuzzy match against `seed/merchants.csv` (rapidfuzz ≥ 85) |
| Date / time | Regex set for `MM/DD/YYYY`, `DD-MMM-YY`, ISO; pick the one nearest the top or labelled DATE |
| Totals | Lines matching `SUBTOTAL`, `TAX`, `TOTAL`, `BALANCE DUE`, `AMOUNT PAID`; last amount on the line |
| Line items | Rows between header and SUBTOTAL ending in an amount; a following line of digits/dashes = SKU / item no.; `N @ price` = qty |
| Discounts | Negative amounts or lines with `OFF`, `SAVINGS`, `COUPON`, `DISCOUNT` attach to the previous item |
| Payment | `VISA|MASTERCARD|AMEX|DISCOVER|DEBIT|CASH|APPLE PAY|GOOGLE PAY` + last 4 |
| Return window | `seed/return_policies.csv` by merchant + category; else 30 days; printed "RETURN BY" overrides |

**Restaurant (`food_parser.py`)**: triggered when `classify.py` scores ≥ 0.6 on signals (`SERVER`, `TABLE`, `GUESTS`, `COVERS`, `GRATUITY`, `TIP`, `DINE IN`, `TAKEOUT`). Produces `food_items[]`, `serves` from GUESTS/COVERS, `tip`.

**Validation**: `abs(sum(paid) + tax + tip − total) ≤ 0.05` else `flags.append("totals_mismatch")`.

### 8.4 Card statements

- CSV: detect issuer by header signature against `seed/issuer_profiles/*.yaml` (`date_col`, `desc_col`, `amount_col`, `sign`, `category_col`); unknown → UI column mapper, saved as a user profile.
- PDF: `pdfplumber.extract_tables()`; fallback regex per issuer.
- Category: issuer category → normalised map; else `seed/merchant_rules.csv` keyword rules; user recategorisation writes a user-level rule.
- `dedupe_hash = sha256(f"{card_last4}|{date}|{amount}|{normalise(merchant)}")`.
- Matching: same user, `card_last4`, `amount` exact, `abs(date diff) ≤ 2` → set `matched_purchase_id` and **skip** inserting a ledger row (purchase already counted).

## 9. Crawler and parallel processing

### 9.1 Principle: no direct integrations

The app never fetches retailer pages or calls retailer APIs. All of that runs in `crawler-sandbox`, which executes open-source crawlers (Scrapy, scrapy-playwright, extruct) from its own shell. The only contract is two Redis streams with versioned JSON Schemas in `app/crawl/contracts/` (copied into the sandbox at build time).

```
beat ─► worker-crawl.dispatch_due ─► XADD crawl:jobs ─► crawler-sandbox (runner.py → scrapy crawl …)
                                                                 │
web / alerts ◄─ store ◄─ validate ◄─ worker-crawl.ingest ◄─ XADD crawl:results
```

### 9.2 Concurrency model

| Work | Where | Mechanism | Limit |
| --- | --- | --- | --- |
| Pick due items | worker-crawl | Postgres `FOR UPDATE SKIP LOCKED`, batches of 200 | per dispatch |
| Distribute jobs | Redis | stream `crawl:jobs`, consumer group `sandbox` | one consumer per sandbox replica |
| Run spiders | crawler-sandbox | `runner.py` spawns up to `SANDBOX_SPIDER_PROCS` (4) `scrapy crawl` subprocesses in parallel | 4 processes |
| HTTP fetch | crawler-sandbox | Scrapy reactor, `CONCURRENT_REQUESTS=64`, `CONCURRENT_REQUESTS_PER_DOMAIN=2`, AutoThrottle, `ROBOTSTXT_OBEY=True` | per spider process |
| JS pages | crawler-sandbox | scrapy-playwright, `PLAYWRIGHT_MAX_CONTEXTS=4` | domains flagged `needs_js` only |
| Ingest results | worker-crawl | `XREADGROUP` on `crawl:results`, thread pool of 4 | |
| OCR / PDF | worker-ocr | Celery prefork processes, queue `ocr` | 1 per core |

### 9.3 Contracts

```json
// crawl-job.v1
{ "v": 1, "job_id": "uuid", "kind": "price|deal_feed|receipt_link",
  "items": [{ "tracked_item_id": "uuid", "url": "https://…", "domain": "example.com",
              "needs_js": false, "api_source": "bestbuy|null", "sku": "optional" }] }

// crawl-result.v1
{ "v": 1, "job_id": "uuid", "tracked_item_id": "uuid", "ok": true,
  "price": "359.99", "currency": "USD", "in_stock": true,
  "source": "api|jsonld|opengraph", "observed_at": "2026-12-18T10:00:00Z",
  "error": null }
```

Deal-feed results carry `deals: [{ retailer, title, url, price, list_price, tags[], expires_at }]`.

### 9.4 Dispatcher and ingester (app side)

```python
# app/crawl/dispatcher.py
CLAIM_SQL = text("""
  UPDATE tracked_items SET next_check_at = now() + interval '15 minutes'
  WHERE id IN (SELECT id FROM tracked_items
               WHERE active AND next_check_at <= now()
               ORDER BY next_check_at LIMIT :n FOR UPDATE SKIP LOCKED)
  RETURNING id, url, retailer_domain, needs_js, api_source, sku
""")


async def dispatch_due(n: int = 200) -> int:
    rows = await claim(CLAIM_SQL, n)  # 15-min lease: crashed jobs retry automatically
    if rows:
        job = CrawlJobV1(job_id=uuid4(), kind="price", items=[to_job_item(r) for r in rows])
        await redis.xadd("crawl:jobs", {"payload": job.model_dump_json()}, maxlen=10_000)
    return len(rows)


# app/crawl/ingest.py
async def ingest_results() -> None:
    for msg_id, fields in await redis.xreadgroup(
        "app", "ingest-1", {"crawl:results": ">"}, count=500, block=5000
    ):
        try:
            result = CrawlResultV1.model_validate_json(fields["payload"])  # schema gate
            await store_observation(result)  # price_observations, next_check_at, failures
            await evaluate_alerts(result)  # price drop / buy advice
        except ValidationError:
            metrics.crawl_result_rejected.inc()  # never store unvalidated data
        finally:
            await redis.xack("crawl:results", "app", msg_id)
```

Validated values are treated as untrusted text: prices parsed to `Decimal` with bounds (0 < price < 100 000), URLs re-checked, strings length-capped and HTML-escaped in templates.

### 9.5 Sandbox side

```sh
# crawler_sandbox/entrypoint.sh — the sandbox's own shell
set -eu
exec python runner.py          # long-running consumer; restarts via compose
```

```python
# crawler_sandbox/runner.py (abridged)
async def main():
    sem = asyncio.Semaphore(int(os.environ.get("SANDBOX_SPIDER_PROCS", 4)))
    while True:
        for msg_id, f in await r.xreadgroup(
            "sandbox", HOST, {"crawl:jobs": ">"}, count=4, block=5000
        ):
            asyncio.create_task(run_job(sem, msg_id, json.loads(f["payload"])))


async def run_job(sem, msg_id, job):
    async with sem:
        path = f"/tmp/{job['job_id']}.json"
        Path(path).write_text(json.dumps(job))
        spider = {"deal_feed": "deals", "receipt_link": "receipt_link"}.get(job["kind"], "price")
        proc = await asyncio.create_subprocess_exec(
            "scrapy", "crawl", spider, "-a", f"job_file={path}", "-s", "LOG_LEVEL=INFO"
        )
        await asyncio.wait_for(proc.wait(), timeout=900)
        await r.xack("crawl:jobs", "sandbox", msg_id)
```

```python
# crawler_sandbox/hlcrawl/spiders/price.py (abridged)
class PriceSpider(scrapy.Spider):
    name = "price"

    def start_requests(self):
        job = json.load(open(self.job_file))
        for it in job["items"]:
            if it.get("api_source") and api_key_for(it["api_source"]):
                yield api_request(it)  # user-supplied key, from /run/secrets
            else:
                yield scrapy.Request(it["url"], meta={"item": it, "playwright": it["needs_js"]})

    def parse(self, response):
        data = extruct.extract(
            response.text, base_url=response.url, syntaxes=["json-ld", "opengraph"]
        )
        price, stock, source = price_from_jsonld(data) or price_from_og(data) or (None, None, None)
        yield result(response.meta["item"], price, stock, source)  # pipeline → XADD crawl:results
```

Spider order of sources: **user API key → JSON-LD `Product`/`Offer` → OpenGraph price tags**. No CSS-selector scraping of retailer markup in v1; an item with none of these gets `ok: false, error: "no_structured_price"` and the UI offers manual price entry.

5 consecutive failures → `tracked_items.active=false`, spider health metric incremented, user alert "price tracking paused".

### 9.6 Cadence (`next_check_at`)

| Kind | Interval |
| --- | --- |
| `return`, > 3 days left | 6 h |
| `return`, ≤ 3 days left | 2 h |
| `watch`, `event` | 12 h |
| Deal feeds | 24 h |
| `return` after `return_by` | deactivate |

### 9.7 Alert engine and buy advice

```python
def price_drop(paid: Decimal, now: Decimal) -> bool:
    return now < paid and (paid - now >= 2 or (paid - now) / paid >= Decimal("0.03"))


def advice(
    series: list[Obs], target: Decimal | None, event_date: date | None, ship_days=5
) -> Advice:
    low90 = min(o.price for o in series_last(series, 90))
    cur = series[-1].price
    if target and cur <= target:
        return Advice("BUY_NOW", "At or below your target")
    if cur <= low90 * Decimal("1.03"):
        return Advice("BUY_NOW", "Within 3% of 90-day low")
    if event_date and days_until(event_date) <= ship_days + 2:
        return Advice("BUY_NOW", "Needed before the event")
    if slope(series_last(series, 14)) < 0:
        return Advice("WAIT", "Price falling for 14 days")
    if upcoming_sale_window(days=30) and not event_date:
        return Advice("WAIT_FOR_SALE", "Sale window within 30 days")
    return Advice("NEUTRAL", "No strong signal")
```

Beat schedule (`app/workers/schedule.py`):

| Task | Every |
| --- | --- |
| `crawl.dispatch_due` | 5 min |
| `crawl.ingest_results` | continuous (long-running task) |
| `alerts.return_reminders` (7/3/1 days) | 1 h |
| `alerts.renewal_reminders` (30/7 days) | daily 07:00 |
| `deals.refresh_feeds` | daily 03:00 |
| `maintenance.reconcile_spend_ledger` | daily 02:00 |
| `maintenance.create_price_partitions` | monthly |

## 10. Deals matching (dashboard)

Score each active deal per user:

```
score = 3·(event_item match) + 2·(watchlist match) + 2·(preferred store/brand) + 1·(hobby/travel tag match)
order by expires_at asc, score desc; show top 10; tag with matched member and reason
```

Matching uses tag overlap between `deals.tags` and the user's / members' hobbies, `shopping_prefs`, `travel_prefs` and active event / watch items.

## 11. API implementation conventions

- One router per tag in `app/api/v1/<tag>.py`; `APIRouter(prefix="/<tag>", tags=["<Tag>"])`.
- Every route declares `response_model`, `summary`, `description`, error `responses`, and request examples (`Body(..., examples=…)`) — Swagger is a deliverable.
- Request models end in `In`, responses in `Out`; never return Mongo docs directly.
- Use `Annotated` dependencies: `CurrentUser = Annotated[User, Depends(get_current_user)]`.
- `GET /meta/routes` iterates `app.routes` and returns `[{method, path, name, tags, summary}]`.
- Long jobs: return `JobAccepted(job_id=task.id)` with status 202.
- Errors raise domain exceptions (`NotFound`, `Conflict`, `ValidationFailed`) mapped to problem+json in `core/errors.py`.

## 12. UI implementation conventions

- `base.html` holds the shell: sidebar (≥ 1024 px), icon rail (640–1023 px), bottom tab bar (< 640 px) with Home, Purchases, **+**, Plans, More. Logout lives in the sidebar footer / More menu.
- Pages render full HTML; interactions swap partials: `hx-get="/ui/partials/returns" hx-target="#returns" hx-swap="outerHTML"`.
- Page routes call the same **services** as the API — no business logic in templates or page routes.
- Collapsibles use native `<details>/<summary>`.
- Charts: Chart.js fed by a JSON endpoint; colours: Food `#0F766E`, Travel `#2563EB`, Electronics `#D97706`, Household & other `#9CA3AF`.
- Design tokens (Tailwind config): ground `#F6F7F9`, ink `#111827`, muted `#4B5563`, accent `#0F766E`, warning `#B45309`, critical `#B91C1C`; fonts Inter (body), Space Grotesk (headings).
- Accessibility: real `<button>`/`<a>`/`<label>`; touch targets ≥ 44 px; colour contrast ≥ 4.5:1; `aria-live="polite"` region for SSE updates.
- PWA: `manifest.webmanifest`, service worker caches static assets only (no API responses with PII).
- Mockups are the visual reference: https://claude.ai/artifact/BfYoFHxRmuE6SGntJ4DhWP

## 13. Coding standards

- Python 3.12, type hints everywhere; `mypy --strict` on `app/services`, `app/ingest`, `app/crawl`.
- `ruff` (lint + format), line length 100; imports sorted by ruff.
- Async all the way in request paths; blocking libs (Tesseract, OpenCV, pdfplumber) only in workers or executors.
- Money: `Decimal`, quantised to `0.01` with `ROUND_HALF_UP`; never `float`.
- Time: store UTC `datetime` with tz; convert to user tz at the edge.
- No secrets in code or logs; config only via `Settings`.
- Functions ≤ 50 lines where practical; services are pure-ish and unit-testable (inject repos).
- Logging: `structlog` JSON; include `request_id`, `user_id` (hashed), never email, tokens, raw OCR text or card numbers.
- Feature flags in `Settings` (e.g. `FEATURE_EMAIL_ALERTS`).

## 14. Testing strategy

| Level | Scope | Tools |
| --- | --- | --- |
| Unit | services, parsers, advice, dedupe, PAN mask | pytest, hypothesis for money / date maths |
| Ingest golden tests | ≥ 30 receipt fixtures (retail, restaurant, faded, PDF text, PDF scanned) with expected JSON | pytest parametrised; accuracy report in CI |
| Crawl | spider fixtures (saved HTML / JSON-LD / API JSON) via Scrapy contracts; contract schema tests; ingester rejects bad results; sandbox network-isolation probe | pytest, scrapy check, jsonschema |
| API | every endpoint: auth, happy path, 4xx | httpx `AsyncClient`, testcontainers Mongo/Postgres/Redis |
| Contract | OpenAPI snapshot diff in CI | `schemathesis` smoke run |
| UI smoke | login → onboarding → upload → confirm → dashboard at 390 / 768 / 1280 px | Playwright |

Coverage gate: 80% lines on `app/services`, `app/ingest`, `app/crawl`.

## 15. CI/CD

GitHub Actions on every PR:

1. `ruff check`, `ruff format --check`, `mypy`
2. `pytest -n auto` with service containers
3. Receipt accuracy report (fails if field accuracy drops > 2 pts vs `main`)
4. OpenAPI snapshot diff (breaking change → fail unless labelled `api-breaking`)
5. `docker build` + Trivy image scan (fail on HIGH/CRITICAL)

On merge to `main`: tag image `homeledger:<sha>`; release tags `vX.Y.Z` push `latest`.

## 16. Git workflow

- Trunk-based: short-lived branches `feat/<story-id>-<slug>`, `fix/…`, `chore/…`.
- Conventional Commits (`feat(receipts): parse restaurant covers`).
- PR template: story link, screenshots at 3 widths, migration notes, checklist from DoD.
- Alembic: one migration per PR max; always include `downgrade()`.

## 17. Security checklist (per PR touching inputs or data)

- [ ] Query scoped by `user_id`
- [ ] Input validated by Pydantic; size limits enforced
- [ ] No outbound retailer call from app code (all fetching lives in `crawler_sandbox`)
- [ ] Receipt links are fetched by the sandbox `receipt_link` spider, never by app code
- [ ] No PII / secrets in logs
- [ ] PAN masking applied to any raw text stored
- [ ] CSRF token on new form posts
- [ ] New dependency reviewed (licence, maintenance, CVEs)

## 18. Phase task breakdown

### Phase 1 — Foundation
- [ ] Repo scaffold, `pyproject.toml`, pre-commit, ruff, mypy
- [ ] Dockerfile, compose (dev/prod profiles), Makefile (`up`, `migrate`, `demo`, `test`, `backup`)
- [ ] Settings, logging, request-id middleware, problem+json errors
- [ ] Mongo + Postgres clients, Alembic baseline, index bootstrap
- [ ] `/health`, `/meta/routes`, Swagger tags and metadata
- [ ] `base.html` responsive shell, Tailwind build

### Phase 2 — Identity
- [ ] Register / login / refresh / logout, cookie + bearer modes, rate limits
- [ ] Onboarding steps 1–5 API + pages; resume logic
- [ ] Family CRUD; invite tokens; register-from-invite linking

### Phase 3 — Purchases
- [ ] Purchase CRUD (retail + food), dual-write to `spend_ledger`, reconciler
- [ ] Return policy seed, `return_by` computation, Mark kept
- [ ] Purchases page, filters, return-window `<details>` widget

### Phase 4 — Ingestion
- [ ] Upload / link endpoints, GridFS, job status, SSE
- [ ] OCR worker: preprocess, Tesseract, classify, retail + food parsers, validation, PAN mask
- [ ] Review-and-confirm page with confidence highlighting
- [ ] Statement CSV/PDF import, issuer profiles, mapper UI, categorisation, dedupe, receipt matching
- [ ] Golden receipt fixtures + accuracy report

### Phase 5 — Monitoring
- [ ] `tracked_items`, `price_observations` partitions
- [ ] Crawl contracts (`crawl-job.v1`, `crawl-result.v1`) + schema tests
- [ ] `crawler_sandbox` image: runner, price / api_price / deals spiders, pipelines, hardened compose service and networks
- [ ] Dispatcher with SKIP LOCKED leasing; result ingester with schema gate; cadence rules
- [ ] Isolation test: sandbox cannot reach Mongo, Postgres or web (CI network probe)
- [ ] Alert engine (price drop, return, renewal); alerts API + bell menu
- [ ] Events + event items; watchlist + advice; policies & subscriptions

### Phase 6 — Dashboard & polish
- [ ] Deals feed + scoring; Deals for you table
- [ ] Spend by member × category chart with period toggle
- [ ] PWA manifest + service worker; mobile pass at 390 px
- [ ] Demo seed; Playwright smoke; release v1.0.0

## 19. Open items for engineering

- Retailer priority list (from PO) — sets which affiliate / product API spiders to build first in Phase 5.
- Confirm host spec for NFR benchmarks (target: 4 cores / 8 GB).
- Decide email provider for SMTP alerts (optional for v1).

## 20. As built (v0.2.0)

- **First run:** `python3 scripts/setup.py` (see README). The `migrate` service runs `alembic upgrade head`, `python -m app.db.indexes` and `python -m app.cli.seed` on every start.
- **Timestamps:** every Mongo document written by the app carries `created_at` / `updated_at` (UTC); every Postgres table has both columns and a `set_updated_at()` trigger (migration `0002`).
- **Context object:** `app/core/context.py` builds one `Ctx` (Mongo, Postgres, Redis, crawl Redis, file store, job queue) shared by API routes, page routes, Celery tasks and the seed script. Celery tasks run each job with fresh clients via `app/workers/runner.py`.
- **Jobs:** services call `ctx.jobs.enqueue(name, *args)`; production uses Celery, tests use `InlineJobs` (runs the job immediately), so a test can follow a receipt from upload to purchase.
- **Tests:** `tests/unit` (parsers, rules, OCR fixture), `tests/integration` (API flows, browser-style form flows with cookies and CSRF origin check, seed). Integration tests need Postgres + Redis (`TEST_POSTGRES_DSN`, `TEST_REDIS_URL`); Mongo is mocked with mongomock-motor. Sandbox extractor tests live in `crawler_sandbox/test_extract.py`.
- **Crawler sandbox:** `crawler_sandbox/runner.py` consumes `crawl:jobs` (consumer group `sandbox`, reclaims stale jobs after 30 min) and runs `scrapy crawl price|deals|receipt_link` subprocesses (Scrapy ≥ 2.13 `async start()`). `PublicOnlyMiddleware` blocks private/loopback/link-local targets. Results are validated by the pipeline and again by the app.
- **Security headers:** `X-Content-Type-Options`, `X-Frame-Options: DENY`, `Referrer-Policy`; cross-site form posts rejected by Origin check; cookies `SameSite=Lax`, `Secure` when `COOKIE_SECURE=true`.


## 21. As built (v0.3.0)

### 21.1 New modules

| Module | Responsibility |
| --- | --- |
| `app/ingest/totals.py` | `reconcile()` checks and repairs receipt arithmetic; `allocate()` splits tax/coupons across lines exactly |
| `app/services/matching.py` | Same-item vs similar-item scoring (GTIN, model codes, sizes, brand, title overlap) |
| `app/services/market.py` | Active users, market-search dispatch, result handling, `price_match` alerts, best offer per purchase, returnable now |
| `app/services/notify.py` | Outbox, SMTP/Twilio senders, preferences, alert delivery, daily/weekly digests |
| `app/services/inbox.py` | IMAP reader for emailed YES/NO replies |
| `app/services/incoming.py` | Incoming-payment schedule maths, cycles, prompts, confirmations, reply parsing, signed links |
| `app/workers/tasks_notify.py` | Celery tasks `notify.*` (crawl queue) |
| `crawler_sandbox/hlcrawl/spiders/market.py` | Search-page (JSON-LD/microdata) and Best Buy API product search |
| `app/web/pages_incoming.py` | `/payments` editable table (HTMX rows), `/r/pay/{token}` confirm page, notification settings |

### 21.2 Schedules (beat)

| Task | When |
| --- | --- |
| `notify.market_search` | hourly at :20 |
| `notify.deliver_alerts` | every 5 minutes |
| `notify.digests` | hourly at :10 (sends at `digest_hour`, weekly on `weekly_day`) |
| `notify.incoming_payments` | hourly at :15 (checks go out from `payment_prompt_hour`) |
| `notify.poll_inbox` | every 5 minutes (only when IMAP is configured) |
| `notify.retry_failed` | every 30 minutes, up to 5 attempts |

### 21.3 Migration 0003

`tracked_items` + `next_market_at`, `last_market_at`, `market_query`, `gtin`, `brand`, `model`, `line_no`; new `market_offers`; `alerts.notified_at`; new `incoming_payments`, `incoming_cycles` (both with the `updated_at` trigger). Config documents are upgraded in place to `version: 2` (return reminders become 7, 2, 1, 0 days and email alerts are switched on, unless an admin changed them).

### 21.4 Rules worth knowing

* A link in an email never changes data on GET (mail scanners open links); the page POSTs.
* An SMS reply must come from the payment owner's phone; with several open checks it must carry the 6-character code.
* A purchase edit keeps price history and offers: tracked rows are updated in place by `(purchase_id, line_no)`.
* Totals that still don't add up after repair are kept as printed; the remainder goes to a line-0 ledger row and the purchase shows "check totals" with two fixes: trust the lines, or keep the printed total and work out the tax.

### 21.5 Time zones (UTC storage, per-user display)

* **Store UTC.** Timestamps come from `utcnow()`; Mongo (`tz_aware=True`) and Postgres `timestamptz` keep UTC. Calendar dates with no time of day (purchase date, return-by, due dates, birthdays) are stored as dates (Mongo: midnight UTC) and are never shifted.
* **Per-user zone.** `users.timezone` (IANA name) is set at sign-up from the browser and editable in onboarding step 1, Profile and `PUT /users/me`; it falls back to `APP_TIMEZONE`.
* **Request scope.** `deps._resolve_user` calls `set_timezone(...)`; `today()`, `local_now()` and the Jinja `date`/`when` filters then use the signed-in user's zone for the whole request.
* **Jobs.** Jobs that serve many users run each user inside `with use_timezone(...)`: reminders, alert emails, digests (8 am local), incoming-payment checks (9 am local) and overdue marking, crawl results (owner's zone), emailed confirm links and SMS/email replies (owner's zone). Shared tracking (price checks, market search, expiring return items) uses `earliest_today()` (UTC−12), so an item is kept until its window has closed everywhere.
* **API.** Responses carry UTC instants; screens and emails convert.
