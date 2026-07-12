# Shopify Dual-Market Automation

Production-grade, dual-market automated Shopify operation: Pakistan
domestic (COD) + international (Stripe/PayPal), with AI-driven product
enrichment, fraud/risk defense, WhatsApp order confirmation, programmatic
ad creative, and financial protection daemons.

Read `STATUS.md` first in every session — it tracks what's built, what's
BLOCKED-ON-HUMAN, and what the next buildable step is.

## Speed rules — how to move quickly without cutting corners

- Default to building. Don't ask permission for reversible, local actions
  (writing code, creating files, running tests, standing up local infra).
  Only pause for irreversible or external actions: real money movement,
  real messages to real customers, production deploys, credential rotation.
- Never block a whole day on one missing input. If something needs human
  action (API key, account approval), stub it behind an env var, keep
  building everything around it, and record it once in STATUS.md — don't
  re-ask.
- Batch questions. If you hit several things you need from the user, ask
  once with all of them, not one interruption at a time.
- Work phases in order, but within a phase, parallelize anything with no
  dependency on what you're currently building.
- If unsure whether something is production-grade enough, build the
  production-grade version — never a placeholder "to save time."

## What you cannot do — flag, don't fake

Entity formation, business banking, tax registration, Meta/WhatsApp
verification, courier/supplier contracts, and funding the cash float all
require real-world human action. Never simulate or pretend one of these is
done. Build everything around it that can be built now (schema, client
code, config wired to an env var), and record it in STATUS.md as
BLOCKED-ON-HUMAN with exactly what's needed and where the output plugs
back in.

## Tech stack (fixed — do not substitute without asking)

- Backend: Python 3.12+, FastAPI, async throughout
- Data: PostgreSQL (primary), Redis (cache, idempotency, rate-limit buckets)
- Background work: Celery
- AI: Google Gemini SDK (Google AI Studio; migrated from Anthropic Claude
  -- see STATUS.md), behind a provider-agnostic abstraction
  (app/integrations/ai/), Pydantic for strict schema validation on all
  structured outputs
- Commerce: Shopify Admin GraphQL API (private app), Shopify Markets
- Sourcing: AutoDS (global), Markaz + HHC (Pakistan local)
- Payments: Stripe + PayPal (international), COD (Pakistan)
- Messaging: Meta WhatsApp Cloud API
- Ads: Meta Graph API + Conversions API, TikTok Marketing API + Events API
- Creative: Creatomate or Bannerbear
- Courier: Trax / PostEx
- Secrets: environment-injected from a vault (Doppler / AWS Secrets Manager
  / 1Password) — never hardcoded, never committed. See `app/core/config.py`.
- Observability: Sentry (errors) + structured JSON logs + alerting/paging
  by Phase 6

## Production bar (every day, not just Phase 6)

- No card data ever touches our own servers — Stripe/PayPal hosted
  fields/elements only.
- Every external credential comes from env vars sourced from the vault.
- Every webhook handler verifies its signature and is idempotent.
- Every daemon/loop that spends money (ads) or commits to a financial
  formula (pricing, RTO penalties) has an explicit, testable ceiling.
- Every AI-generated customer-facing text passes a moderation/review step
  before going live — no direct LLM-to-storefront path in regulated
  categories (health, beauty, electronics).
- Tests are mandatory for: HMAC verification, dedup/fraud matching,
  pricing formulas, and circuit breakers — the four places a silent bug
  costs real money. Run `pytest` before considering any of these done.

Never skip, water down, or silently drop an item tagged `[CRITICAL]` or
`[HIGH]` in the roadmap below. Unmarked items are core functionality —
just as mandatory.

---

## The roadmap

Legend: `[CRITICAL]` blocks launch / legal / account-ban risk ·
`[HIGH]` real financial/operational damage at scale · `[HARDENING]`
operational maturity.

### Phase 0 — Legal, Financial & Compliance Foundation (pre-build, parallel track)
- P0.1 `[CRITICAL]` Entity formation: US LLC or UK LTD, required before Stripe/PayPal business accounts approve international payout.
- P0.2 `[CRITICAL]` Business banking: Wise Business (or equivalent) for the international ad float, Pakistan business bank account for COD settlement. Pre-fund $500 USD float before Day 3.
- P0.3 `[CRITICAL]` Tax registration: US economic-nexus check, EU VAT/IOSS if selling into the EU, FBR registration for Pakistan. Wire into Shopify Tax before checkout goes live.
- P0.4 `[CRITICAL]` Data protection program: real retention/deletion procedure for checkout PII and WhatsApp transcripts, not just a published policy page.
- P0.5 `[CRITICAL]` Secrets vault stood up before Day 2's Admin API token exists.
- P0.6 `[HIGH]` Meta Business verification + WhatsApp Business API application started now — approval takes 1-2 weeks and gates Day 13.

### Phase 1 — Infrastructure & Store Foundation (Days 1-5)
Day 1 — Custom Multi-Currency Store Architecture: provision Shopify, configure Markets (Pakistan domestic + Western international), publish localized legal pages.
  + `[CRITICAL]` working cookie-consent banner + data-subject-request intake form wired to P0.4.
  + `[HIGH]` verify/link domain in Meta Business Manager and TikTok Business Center now.
Day 2 — Private Admin App & Rate-Limit Middleware: private app, Read/Write scopes, Redis-backed request tracking.
  + `[CRITICAL]` Admin API token stored in vault, not app config; scopes reviewed for least-privilege.
Day 3 — AutoDS Deep Integration: force imports to Draft, margin floor `M_int = (C_raw * 3.0) + 4.99`.
  + `[HIGH]` document a secondary global supplier (Zendrop/CJ), configured but inactive.
Day 4 — Local Sourcing Data Mapping (HHC/Markaz): register distributor accounts, map SKU structures.
  + `[HIGH]` identify a second local distributor for the highest-velocity SKU category.
Day 5 — Dual-Market Transactional Rails: Stripe/PayPal international, COD Pakistan with +92 RegEx, no zip field, sandbox-test both.
  + `[CRITICAL]` explicit per-market refund/return policy published before checkout opens.

### Phase 2 — Resilient AI Engine, Sync Daemons & Rate Defenses (Days 6-11)
Day 6 — Cloud Infrastructure Shell: FastAPI, Postgres, Redis, live /health route.
  + `[CRITICAL]` automated nightly Postgres backups with a TESTED restore procedure.
  + `[CRITICAL]` error tracking + structured logging (Sentry) from first deploy.
  + `[HIGH]` staging environment mirroring prod, separate credentials/DB.
Day 7 — Webhook Ingestion & Cryptographic Verification: /webhook/product-created, HMAC SHA256, 24h Redis idempotency window.
Day 8 — Multi-Lingual AI Enrichment (Claude Tool Use): Pydantic schemas; Roman Urdu/English for Pakistani suppliers, clean English for Western markets.
  + `[CRITICAL]` hard daily token/spend cap on Claude calls with automatic halt.
  + `[HIGH]` human review queue sampling AI listings before Draft->Active; 100% review for regulated categories.
Day 9 — Dynamic Margin Pricing & Automated Quality Filters: auto-delete listings missing images/trademarked keywords; `Price = (Cost * 2.2) + Courier Fee + 250 PKR RTO Buffer`, rounded to nearest 50 PKR.
Day 10 — Unified Publishing Pipeline: push to Admin GraphQL with exponential backoff; Draft->Active on success.
  + `[HIGH]` pin Admin API version explicitly; calendar a quarterly deprecation review.
Day 11 — Real-Time Inventory & Price Sync Daemon: poll supplier APIs every 6h via Redis token-bucket throttle.
  + `[HIGH]` failover to Day 3/4 backup suppliers on persistent primary-source errors.

### Phase 3 — Risk Protection, Fraud Engines & Communication Gates (Days 12-16)
Day 12 — Localized Address Scrubbing & Fraud Engine: Levenshtein dedup within a rolling 10-min window; blacklist RTO-linked phone numbers as High Risk - Hold.
Day 13 — Meta WhatsApp Cloud API Integration: /webhook/whatsapp, interactive Confirm/Cancel templates on new COD orders.
  + `[CRITICAL]` explicit opt-in capture at checkout before any template is sent; state machine built around Meta's 24-hour session window.
Day 14 — Human-in-the-Loop (HITL) Fallback Routing: sub-85%-confidence replies route to a human support dashboard.
  + `[HIGH]` retention/deletion timer on stored chat transcripts, matching P0.4.
Day 15 — Multi-Vendor Inventory & Split-Shipment Router: split multi-warehouse orders into fulfillment groups; recalculate profitability across courier fees.
Day 16 — Sandboxed Domestic Gateway Stress Testing: simulate duplicate/broken/blacklisted checkouts; verify dedup, WhatsApp firing, manual routing breakout.
  + `[HIGH]` extend simulation to a full order-lifecycle test including returns/refunds.

### Phase 4 — Programmatic Video Creative & Marketing Automation (Days 17-21)
Day 17 — Creatomate/Bannerbear Video Rendering Engine: 9:16 template structure; compile supplier photos into video ads asynchronously.
  + `[CRITICAL]` content-rights check before any supplier photo/video enters a template.
Day 18 — Keyword Blacklist Interceptor & Ad Copy Generation: restricted-terms filter on Claude-generated headlines, automatic rewrite loop on violation.
Day 19 — Ad Network Graph API Handshakes: authorize Meta Graph API + TikTok Marketing API; build/budget/stage campaigns programmatically.
  + `[CRITICAL]` at least two Business Manager/ad account structures per platform from day one.
  + `[HIGH]` Meta Conversions API + TikTok Events API (server-side) alongside the pixel.
Day 20 — Cross-System Distributed Circuit Breaker: inventory daemon -> marketing pipeline; out-of-stock item pauses its ad set within 60 seconds.
Day 21 — Marketing Spending Envelopes & Safety Guardrails: daily spend caps + 2.0 ROAS floor over trailing 48h, auto-pause on breach.
  + `[HIGH]` written contingency runbook for ad account suspension.

### Phase 5 — Logistics Sync, Financial Protection & Enterprise Launch (Days 22-25)
Day 22 — Courier API Integration (Trax/PostEx): on WhatsApp-confirmed COD orders, pass address to courier API, auto-generate waybill.
Day 23 — Global Tracking Sync Daemon: intercept AutoDS/Zendrop tracking numbers, push into Stripe/PayPal transaction objects.
Day 24 — RTO Financial Daemon & Automated Profit Calculation: parse 150-250 PKR RTO penalties back into the profitability model.
  + `[CRITICAL]` chargeback/dispute-rate monitor against Stripe/PayPal suspension thresholds (~1%).
  + `[HIGH]` two-way sync into accounting software (QuickBooks/Xero).
Day 25 — Full Asynchronous Stress-Testing & Live Go-Live: 50 simultaneous global + 50 domestic orders; swap to production credentials.
  + `[CRITICAL]` a failover drill — kill Redis, kill the Postgres primary, kill a worker mid-task, confirm safe degradation and recovery.

### Phase 6 — Observability, Hardening & Scale Readiness (Days 26-30)
Day 26 `[HARDENING]` Full observability stack: alerting/paging wired to error tracker and circuit breakers.
Day 27 `[HARDENING]` CI/CD & regression test suite gated before any deploy.
Day 28 `[HARDENING]` Disaster recovery runbook, rehearsed not just written.
Day 29 `[HARDENING]` Security review: no card data touches our servers, dependency audit, RBAC on admin surfaces.
Day 30 `[HARDENING]` Business operations dashboard: orders, RTO rate, ROAS, chargeback rate, cash float vs. Phase 0 minimums.

### Operational rules (ongoing)
- Global Ad Account Settlement: $500 USD minimum float buffer.
- Pakistan COD Settlement Delay: couriers hold cash 7-14 days; scale local working capital linearly with order volume.
- `[CRITICAL]` Chargeback Ratio Ceiling: 0.75% = amber alert, 1% = hard stop on new international ad spend.
- `[HIGH]` Ad Account Diversification: never run more than ~40% of daily spend through a single ad account.
- `[HIGH]` FX Exposure: recheck local pricing multipliers monthly against actual USD/PKR supplier rates.
- `[HIGH]` API Deprecation Cadence: Shopify retires API versions quarterly.
