# HomeLedger — Product Owner Brief

> Purpose: the single source of product context for anyone (human or AI agent) picking up this project. It says **what** we are building, **for whom**, and **how we know it works**. Technical detail lives in `TECHNICAL_PRODUCT_OWNER.md` and `TECHNICAL_IMPLEMENTATION.md`.

| Field | Value |
| --- | --- |
| Product | HomeLedger (working name) — household marketplace and purchase tracker |
| Status | v0.2.0: all MVP epics implemented; demo accounts `test`/`test` and `admin`/`admin` |
| Last updated | 2026-12-18 (v0.2.0) |
| Design doc | https://claude.ai/artifact/WwwhAjrsnBo1523JBUierp |
| UI mockups | https://claude.ai/artifact/BfYoFHxRmuE6SGntJ4DhWP |

---

## 1. Vision

One self-hosted place where a household sees everything it buys and pays for — purchases, receipts, card spend, insurance, subscriptions — and is told, at the right moment, when it can **save money** (price drop in the return window, a deal that fits an interest or an upcoming event) or **avoid losing money** (return deadline, renewal, expiring deal).

**Product principles**

1. **Act, don't just record.** Every screen leads with what needs attention now (deadline, drop, renewal).
2. **Household first.** Every purchase, deal and event belongs to a family member.
3. **Private by default.** Runs locally in Docker; receipts are parsed on the user's machine; no card numbers stored.
4. **Low-effort capture.** Snap a receipt, paste a link, or drop a statement — the app does the typing.
5. **Works everywhere.** Phone, tablet and desktop from one responsive web app (installable PWA).

## 2. Problem statement

Households lose money in small, frequent ways: missed return windows, price drops after purchase, auto-renewing insurance and subscriptions nobody compared, and deals that expire before anyone notices. The information exists (receipts, card statements, retailer prices) but is scattered across paper, inboxes, bank portals and websites.

## 3. Personas

| Persona | Description | Top needs |
| --- | --- | --- |
| **Household owner** (primary) | Manages money for a family of 2–6; shops online and in store; 20–60 receipts a month | See all spend by person and category; never miss a return or renewal; catch price drops |
| **Family member** | Spouse, teen or adult child, parent; may or may not have own login | Purchases and events tagged to them; optional own account via invite |
| **Integrator / power user** | Technically skilled user automating imports or building on the data | Documented REST API (Swagger), API tokens, stable contracts |

## 4. Scope

### 4.1 In scope — v1 (MVP)

| # | Epic | Summary |
| --- | --- | --- |
| E1 | Identity & onboarding | Login, registration, logout, 5-step onboarding (about you, hobbies, shopping, travel, family) |
| E2 | Family management | Add/edit members, relationship, address same-as-owner, invite-to-register link |
| E3 | Purchase history | Manual entry, list, filters, per-member tagging |
| E4 | Receipt capture | Upload image / PDF / link → OCR → review → confirm; retail and restaurant receipts |
| E5 | Return window tracker | Collapsible widget of open return windows sorted by deadline; reminders |
| E6 | Card statement import | CSV / PDF import; spend by card and category; matching to receipts |
| E7 | Price monitoring | Background crawler for items in return window, watchlist, event lists; price-drop alerts |
| E8 | Events & purchase interests | Birthdays, anniversaries, get-togethers with item lists; watchlist with buy-timing advice |
| E9 | Policies & subscriptions | Insurance (personal, home, auto, rental, travel) and subscriptions with expiry and renewal reminders |
| E10 | Dashboard | Alerts strip, deals ranked by expiry, upcoming plans, spend by member × category |
| E11 | Platform | Docker Compose stack, Swagger, route listing, responsive UI, logout |

### 4.2 Out of scope — v1

- Payments, checkout or purchasing on the user's behalf
- Bank / card account linking (Plaid-style aggregation)
- Native iOS / Android apps (PWA only)
- Multi-tenant SaaS hosting, billing
- Cloud OCR / LLM parsing (designed as an optional adapter, off in v1)

### 4.3 Confirmed decisions

| Decision | Outcome |
| --- | --- |
| Frontend | Server-rendered Jinja2 + HTMX inside the FastAPI app (one Python codebase) |
| OCR | Local-only (Tesseract) for v1 |
| Deal and price sources | Retailer JSON-LD + user-supplied affiliate / product API keys, fetched by open-source crawlers (Scrapy, scrapy-playwright, extruct) running in their own sandboxed container and shell. The app has **no direct retailer integration**; it only exchanges jobs and normalized results with the sandbox |
| Retailers supported first | **Open** — needs a ranked list; each retailer may need its own spider settings |

## 5. User stories and acceptance criteria

Priority: **P0** = MVP blocker, **P1** = MVP, **P2** = fast follow.

### E1 Identity & onboarding

**US-1.1 (P0) Register and log in** — As a household owner, I want to create an account and log in so my data is private to me.
- Given a new email and a password of ≥ 10 characters, when I register, then an account is created and I land on onboarding step 1.
- Given wrong credentials 5 times in a minute, then further attempts are blocked for 1 minute.
- Given I click **Log out**, then my session ends and protected pages redirect to login.

**US-1.2 (P0) Onboarding wizard** — As a new user, I want a guided 5-step setup so the app can personalise deals.
- Steps: (1) name, DOB, phone, address, employer, profession; (2) hobbies — movies, games, gym, sports, magazines, trekking, travel, custom; (3) shopping preferences — household stores, apparel brands, other stores; (4) travel preferences — airlines, places, countries, vacation style; (5) family.
- Each step saves on **Next**; leaving and returning resumes at the last incomplete step.
- All data persists in the MongoDB `users` collection.

### E2 Family management

**US-2.1 (P0) Add family members** — fields: username, name, DOB, relationship, address (same as mine / new address).
**US-2.2 (P1) Invite to register** — a checkbox sends a one-time link; when the member registers, their account links to the existing member record and they see purchases tagged to them.
- Invite links expire after 7 days and work once.

### E3 Purchase history

**US-3.1 (P0) Record a purchase manually** — store, location, date, payment mode, items (name, SKU / item no., qty, price, discount, paid), owner member.
**US-3.2 (P0) Browse history** — newest first; filter by member, category, store, date range; totals update with filters.

### E4 Receipt capture

**US-4.1 (P0) Upload receipt** — image (JPG, PNG, HEIC) or PDF up to 20 MB, or a receipt link.
- Parsing completes in ≤ 30 s for a typical one-page receipt; the UI shows progress.
- Extracted: store, location, date/time, payment mode (+ card last 4), subtotal, tax, discounts, total, paid; per line: item, SKU / item number, qty, unit price, line discount, paid after discount.
**US-4.2 (P0) Restaurant receipts** — detected automatically; extracts dishes, quantity, serves / covers, tip, restaurant, location, date, payment mode.
**US-4.3 (P0) Review & confirm** — receipt image beside the parsed form; low-confidence fields highlighted; I choose the member (default: me), edit, and confirm. Nothing is saved to history until I confirm.
- If line totals + tax − discounts ≠ total (± $0.05) the receipt is flagged "check totals".

### E5 Return window tracker

**US-5.1 (P0)** — collapsible widget on Dashboard and Purchases listing open return windows sorted by soonest deadline, showing paid price, current price, days left, and action (Mark kept / Price adjust / Return & rebuy).
**US-5.2 (P0) Reminders** at 7, 3 and 1 days before the deadline for items not marked kept.
- Return deadline = purchase date + retailer policy days (seeded, user-editable; default 30).

### E6 Card statement import

**US-6.1 (P1)** — upload CSV or PDF statement; transactions are categorised (food, travel, electronics, groceries, apparel, utilities, subscriptions, other) and shown by card, category and total.
- Re-importing the same statement creates no duplicates.
- A transaction matching an existing receipt (card last 4, amount, date ± 2 days) is linked, not double-counted.

### E7 Price monitoring

**US-7.1 (P0)** — items in a return window are price-checked automatically; when the price falls by ≥ $2 or ≥ 3% I get a "price drop" alert with the saving and days left.
**US-7.2 (P1)** — watchlist and event items are checked at least every 12 hours with price history kept.

### E8 Events & purchase interests

**US-8.1 (P1) Events** — birthdays, family day, get-together, meetups, anniversaries; each with date, member(s) and a purchase list.
**US-8.2 (P1) Watchlist** — add an item URL or name + stores to watch, optional target price; see price history and a **Buy now / Wait / Wait for sale** recommendation with a one-line reason.
- For event items, advice also requires delivery before the event date.

### E9 Policies & subscriptions

**US-9.1 (P1)** — record insurance (personal, home, auto, rental, travel) and subscriptions with provider, premium, cycle, start, expiry, auto-renew; reminders 30 and 7 days before expiry.

### E10 Dashboard

**US-10.1 (P0)** — alerts strip (returns, price drops, renewals), Deals for you ranked by expiry and matched to personal / family interests and upcoming plans, Upcoming plans, and Spend by member × category (food, travel, electronics, household & other) with Month / Quarter / Year toggle.

### E11 Platform

**US-11.1 (P0)** — `docker compose up` starts the full stack locally with MongoDB and PostgreSQL.
**US-11.2 (P0)** — all APIs listed in Swagger at `/docs`, plus a JSON route list at `/api/v1/meta/routes`.
**US-11.3 (P0)** — usable on phone (390 px), tablet and desktop.

### Epic 9 — Accuracy, cheaper elsewhere and alerts (v0.3)

| ID | Story | Acceptance criteria |
| --- | --- | --- |
| HL-90 | As a household member I want each purchase's totals checked so I trust the numbers | Items, subtotal, coupons, tax, tip, total and paid are checked; tax rate shown; mismatches flagged with two one-click fixes; tax split across lines so spend per person includes tax |
| HL-91 | As a shopper I want to see what I can still return right now | Dashboard and purchases list the purchases inside their window as of now, value and next deadline; last day highlighted |
| HL-92 | As a shopper I want to know if the same or a similar item is cheaper elsewhere while I can still return | Active users' returnable items are searched in admin-chosen sources; same-item results alert once per store and price; similar items shown and included in the digest |
| HL-93 | As a user I want email alerts daily, weekly, and before a return window closes | Daily digest, weekly summary, reminders 7, 2 and 1 days before and on the last day; texts for urgent ones if switched on; each can be turned off |

### Epic 10 — Recurring incoming payments (v0.3)

| ID | Story | Acceptance criteria |
| --- | --- | --- |
| HL-100 | As a landlord/saver I want a table of money I expect each month | Editable rows: type (rent, interest, fee, commission, referral, other), from, amount, expected day, frequency, until date, last received, Email/SMS alerts |
| HL-101 | After the expected date I want to be asked whether it arrived | Email (and SMS if on) with Yes/Not yet; replying YES/NO by email or text updates it; "received" sets last received date |
| HL-102 | If I don't confirm, keep reminding me, then flag it | Asked once a day for 7 days after the expected date; then the row and a dashboard banner show **Due** in red at login until confirmed |

## 6. Success metrics

| Metric | Target (first 90 days of use) |
| --- | --- |
| Receipts captured via upload vs manual | ≥ 70% upload |
| Receipt fields correct without edit | ≥ 85% of header fields, ≥ 75% of line items |
| Return deadlines missed (item not marked kept, deadline passed with no action) | ≤ 5% |
| Money surfaced by price-drop alerts | Tracked $ per month; goal ≥ $25 / household / month |
| Renewal reminders acted on | ≥ 50% opened before expiry |
| Weekly active households | ≥ 3 sessions / week |

## 7. Release plan

| Phase | Theme | Exit criteria |
| --- | --- | --- |
| 1 | Foundation | Stack runs; health, Swagger, route list live |
| 2 | Identity | US-1.x, US-2.x accepted |
| 3 | Purchases | US-3.x, US-5.1 accepted |
| 4 | Ingestion | US-4.x, US-6.1 accepted |
| 5 | Monitoring | US-5.2, US-7.x, US-8.x, US-9.1 accepted |
| 6 | Dashboard & polish | US-10.1, US-11.3 accepted; demo data; MVP release |

## 8. Open questions and risks

| Item | Owner | Notes |
| --- | --- | --- |
| Which retailers first? | PO | Needed before Phase 5; suggest top 5 by household spend |
| Retailer terms of use | PO / TPO | Some sites forbid scraping → API-only or manual price |
| OCR accuracy on faded thermal receipts | TPO | Mitigated by review screen; optional cloud adapter later |
| Deal coverage | PO | Decided sources (JSON-LD + user API keys via sandboxed crawlers) leave gaps where a retailer publishes no structured data and no key is supplied; those items fall back to manual price entry |

## 9. Glossary

- **Return window** — period after purchase during which an item can be returned; ends at `return_by`.
- **Price adjustment** — retailer refunds the difference when price drops within its policy.
- **Tracked item** — any item the crawler checks: return-window, watchlist or event item.
- **Member** — a family member record; may be linked to its own user account.
