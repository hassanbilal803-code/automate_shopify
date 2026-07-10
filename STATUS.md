# Build Status

Read this first in every session. Updated as work progresses — treat it
as the single source of truth for what's done vs. blocked, not the chat
history.

## Built and tested (604 tests passing, `pytest -v`; Postgres-integration
## tests self-skip without a live DB; dependency set confirmed free of
## known vulnerabilities as of the Day 29 audit below)

| Roadmap item | What exists | File(s) |
|---|---|---|
| P0.5 / Day 2 — secrets pattern | `Settings` reads every credential from env, vault-ready, fails loudly if a required var is missing | `app/core/config.py` |
| Day 6 — infra shell | FastAPI app, async Postgres engine + session factory, Redis client, `/health` checks both live | `app/main.py`, `app/core/db.py`, `app/core/redis_client.py` |
| Day 6 `[CRITICAL]` — structured JSON logging gap found and closed this session | `structlog.configure()` in `app/main.py` was dead configuration: every one of this codebase's 12 loggers (all Celery tasks, both webhook handlers, the alerting choke point) logs via plain stdlib `logging.getLogger(name)`, and `structlog.configure()` only affects loggers obtained through `structlog.get_logger()`, which nothing in the app calls. Empirically confirmed the real output was plain text (`INFO:tasks.whatsapp:order_id=42 ...`), not JSON. Worse, `app/core/celery_app.py` never imports `app.main` at all, so the Celery worker/beat process -- where nearly all of this app's actual business logic and logging happens -- never ran that setup in the first place and would fall back to Celery's own default plain-text format. Fixed with `app/core/logging_config.py`: a `configure_logging()` that installs `structlog.stdlib.ProcessorFormatter` as the formatter on the root logger's handler, bridging every existing stdlib `logger.info/warning/error(...)` call site straight into structlog's JSON renderer with zero call-site changes. Called from `app/main.py` on FastAPI startup and from a Celery `setup_logging` signal handler in `app/core/celery_app.py` (connecting to that signal is what stops Celery installing its own default logging config over top). Live-verified against the real running Celery worker: triggered the real `send_order_state_ack` task against a real order both inside and outside the Day 13 session window and confirmed the actual worker log lines from the `tasks.whatsapp` and `guardrails.alerting` loggers came out as valid JSON with correct `logger`/`level`/`timestamp`/`event` fields -- not just in an isolated unit test. Test-only order/alert rows cleaned up after | `app/core/logging_config.py`, `app/main.py`, `app/core/celery_app.py`, `tests/test_logging_config.py` |
| Day 6/26 `[CRITICAL]` — Sentry error tracking never reached the Celery worker, found and closed this session | Same root cause as the logging gap directly above, caught by checking the adjacent code once that pattern was found: `sentry_sdk.init(...)` only ever lived in `app/main.py`, which the Celery worker/beat process never imports -- so an unhandled exception inside any Celery task (the product pipeline, WhatsApp sends, courier bookings, ad copy generation, inventory sync, retention purges -- effectively all of this app's real business logic) was never reported to Sentry, only exceptions on the FastAPI request path were. Fixed by extracting the init call into `app/core/error_tracking.py::configure_error_tracking(settings)` and calling it from both `app/main.py` and `app/core/celery_app.py`; confirmed `sentry_sdk`'s `CeleryIntegration` is already importable with the pinned `sentry-sdk` version, so no new dependency was needed. No real Sentry account/DSN exists yet (added as BLOCKED-ON-HUMAN #14 below -- somehow never tracked there before now), so this is verified via a mocked `sentry_sdk.init` call-count/args assertion plus confirming the real no-DSN path is a safe no-op (no network call attempted) -- there's no way to live-verify actual event delivery without a real account | `app/core/error_tracking.py`, `app/main.py`, `app/core/celery_app.py`, `tests/test_error_tracking.py` |
| Day 6 `[CRITICAL]` — automated backups + tested restore procedure | A genuinely missed gap found this session: no backup/restore mechanism existed anywhere in the codebase. `pg_dump`/`pg_restore` scripts (via the live `postgres` docker-compose service, since this host has neither installed directly) plus a GitHub Actions nightly cron workflow (currently a documented no-op pending a real production DB secret). Actually rehearsed, not just written: backed up the real dev database, restored into a scratch database, and verified both row counts *and* row-level content (including custom Postgres enum types and the `alembic_version` table) matched exactly — turned into a repeatable, self-skipping pytest too | `scripts/backup_database.sh`, `scripts/restore_database.sh`, `.github/workflows/nightly-backup.yml`, `RUNBOOK.md`'s new "Backup & Restore" section |
| Day 6/9/12/13/15 — persistence layer | SQLAlchemy models for `products`, `orders`, `rto_blacklist_entries`, `whatsapp_message_logs`, `order_line_items`; nine Alembic migrations (0001-0009) | `app/models/*.py`, `migrations/versions/*.py` |
| Day 7 — webhook ingestion | HMAC SHA256 verification (Shopify + Meta), 24h Redis idempotency, `/webhook/product-created` **and** `/webhook/order-created` routes, real payload parsing/market-category inference, WhatsApp opt-in capture from checkout `note_attributes`, line-item/vendor parsing | `app/core/security.py`, `app/core/idempotency.py`, `app/webhooks/shopify.py`, `app/webhooks/shopify_mapping.py` |
| Day 13/14 — WhatsApp send-side, fully wired | Confirm/Cancel interactive template sent on opted-in, non-held COD orders; inbound button/free-text replies classified (English + Roman Urdu keyword matching, word-boundary safe) and routed to confirm/cancel/human-fallback/ignore; 24h session-window tracking; every message logged with a scheduled Celery-beat retention purge (Day 14 [HIGH] / P0.4) | `app/services/whatsapp_state_machine.py`, `app/integrations/whatsapp_client.py`, `app/repositories/whatsapp_repo.py`, `app/tasks/whatsapp_tasks.py`, `app/webhooks/whatsapp.py`, `app/webhooks/whatsapp_mapping.py` |
| Day 14 `[HIGH]` — the HITL "human support dashboard" itself, found missing and built this session | `WhatsAppMessageLog`'s own docstring literally flagged it: "routed_to_human ... for the (not yet built) human support dashboard to query." The classify/route decision existed and was persisted, but nothing ever queried or surfaced it -- there was no way for a human to actually see or act on a low-confidence reply, so an order flagged `routed_to_human` sat in `PENDING_CONFIRMATION` forever with no automated *or* manual path forward. Built: `whatsapp_repo.list_pending_human_review` (joins to the order and filters on both `routed_to_human=True` and the order still being `PENDING_CONFIRMATION`, so a resolved order's stale flagged rows don't linger in the queue -- same "derive pending-ness from current state, don't add a second flag that can drift" reasoning as `product_repo.list_pending_review`); `resolve_human_reviewed_order_async` (a human, having determined the customer's actual intent by phone or by reading the message, fires the exact same downstream effects the automated path would have -- the session-window-gated ack send and, on confirm, Day 22's waybill booking); and `scripts/whatsapp_human_queue.py` (`list` / `resolve <order_id> confirm\|cancel`), a CLI script per the established zero-admin-HTTP-surface convention. Live-verified against the real running app: created a real order and a real `routed_to_human` message, confirmed `list` showed it, ran `resolve 10649 confirm` and watched the real Celery worker enqueue and process both the ack send and the waybill booking (each failing only at the expected/genuine "not configured" step -- WhatsApp credentials and Trax/PostEx contract, both pre-existing BLOCKED-ON-HUMAN items, not new bugs), confirmed the order's status flipped to `confirmed` in Postgres, and confirmed the queue was empty afterward. Test data cleaned up after | `app/repositories/whatsapp_repo.py`, `app/tasks/whatsapp_tasks.py`, `scripts/whatsapp_human_queue.py` |
| Day 26/30 `[HARDENING]` — guardrail alert *detail* view found missing, built this session | A systematic sweep for functions with zero production call sites (only referenced from their own tests) turned up `guardrail_alert_repo.list_recent`, whose own docstring said "Day 30 seed... for a future business-ops dashboard" -- but `scripts/business_dashboard.py` only ever called the separate `dashboard_repo.count_recent_alerts_by_severity`, so a human saw e.g. "CRITICAL: 2" with no way to see *what* those two alerts actually were short of querying Postgres directly. Added an `alerts` subcommand (`python scripts/business_dashboard.py alerts --limit N`) that prints each recent alert's id/severity/name/message/context in full, reusing `list_recent` as-is. The same sweep also found `whatsapp_state_machine.decide_outbound_reply_kind` (the enum-returning wrapper this session's earlier Day 13 session-window fix should have used) was bypassed in favor of calling the lower-level `is_within_session_window` directly -- refactored `_send_order_state_ack_async` to call the actual designed function; behavior-identical (confirmed via the existing session-window tests, unchanged), just using the abstraction that was actually built for this. Also removed one genuinely dead function found by the same sweep: `whatsapp_repo.count_messages`, zero callers anywhere, no test coverage, no roadmap item asks for a raw message count. Live-verified `alerts` against the real DB: fired a real session-window guardrail alert via the real Celery worker, then confirmed `python scripts/business_dashboard.py alerts` printed its exact id/message/context | `scripts/business_dashboard.py`, `app/tasks/whatsapp_tasks.py`, `app/repositories/whatsapp_repo.py` |
| Day 7 `[CRITICAL]`-adjacent — lost enrichment-task enqueue, found and closed this session | Same zero-production-caller sweep found `product_repo.list_pending_enrichment`'s sibling gap: the webhook commits a product's `PENDING_ENRICHMENT` row and calls `process_product_created.delay(product_id)` in the same request -- if that `.delay()` call or the broker drops the message before Celery ever sees it (a Redis hiccup at that exact instant, or the process crashing between the two), the product sits stuck forever with no automated retry and no visibility, since Celery's own retry logic never starts if the task is never received. Built `product_repo.list_never_attempted_pending_enrichment` (filters on `enrichment_attempts == 0` -- the field `_run_pipeline` increments and commits *before* any transient-error retry path, so this precisely targets "never even tried once" and never races a product legitimately mid-retry, even one waiting out a ~24h Claude spend-cap reset) plus a new Celery-beat sweep, `requeue_stale_pending_enrichment_products` (every `ENRICHMENT_REQUEUE_SWEEP_INTERVAL_MINUTES`, default 15m; grace period `ENRICHMENT_REQUEUE_STALE_AFTER_MINUTES`, default 30m). Live-verified against the real running worker: created a real product, backdated its `created_at` by 2 hours to simulate a lost enqueue, ran the real sweep task, and confirmed it was correctly picked up and re-enqueued (failing only at the expected/genuine "ANTHROPIC_API_KEY not configured" step) -- the same sweep also correctly picked up ~88 pre-existing stale rows already sitting in this dev DB from earlier test runs, proving the query's filter logic against real, not just synthetic, data. Test-only product row cleaned up after | `app/repositories/product_repo.py`, `app/tasks/product_pipeline.py`, `app/core/celery_app.py`, `app/core/config.py` |
| Day 6/27 `[HARDENING]` — model/migration schema drift, found and fixed this session | A new audit method this pass: `alembic check` (compares live DB schema + current migrations against the actual SQLAlchemy model metadata) turned up two real, pre-existing drifts dating back to migration 0001. (1) Every `created_at`/`updated_at` column across all seven `TimestampMixin` tables was created `nullable=True` in every migration, while the ORM models' `Mapped[datetime]` annotation has always meant NOT NULL -- confirmed zero actual NULL rows exist (server_default=func.now() means every real insert already populates both), so this was a schema-integrity gap, not a live bug, closed with migration 0009 plus making `TimestampMixin` state `nullable=False` explicitly so the drift can't quietly reappear. (2) `whatsapp_message_logs.created_at` has a deliberate DB index (migration 0003, backing the retention purge's range scan) that the model never declared, which `alembic check` was flagging for *removal* on the next autogenerate -- fixed by declaring `index=True` on that one model's `created_at` override, since the migration is right and the model was the stale side. Verified live: `alembic check` now reports "No new upgrade operations detected" both against the long-lived dev DB and a completely fresh database migrated from scratch (matching CI's clean-container setup); a full `alembic downgrade -1` / `upgrade head` round-trip on migration 0009 also completed cleanly. Also added `alembic check` as its own CI step (`.github/workflows/ci.yml`, right after `alembic upgrade head`, before `pytest`) -- Day 27's CI/regression gate ran migrations but never verified they actually matched the models, which is exactly how this drift went undetected for 9 migrations in the first place | `migrations/versions/20260710_0009_timestamp_not_null.py`, `app/models/base.py`, `app/models/whatsapp_message.py`, `.github/workflows/ci.yml` |
| P0.5 `[CRITICAL]` — `.env.example` drifted out of sync with `Settings`, found and fixed this session | A fifth audit method: diffing every `Field(..., alias=...)` in `app/core/config.py` against every line in `.env.example`. Found 18 real settings missing -- including six tied directly to still-pending BLOCKED-ON-HUMAN credentials (`AUTODS_API_BASE_URL`/`AUTODS_API_KEY`, `BACKUP_SUPPLIER_API_BASE_URL`/`BACKUP_SUPPLIER_API_KEY`, `TRAX_API_BASE_URL`, `POSTEX_API_BASE_URL`) plus twelve operational tuning knobs (enrichment sampling/requeue, inventory sync throttle/failover, Shopify's own outbound token bucket, the ad-float minimum, ad-copy rewrite bound, Celery's visibility timeout, order PII retention). This directly contradicted BLOCKED-ON-HUMAN #4's own claim that "`.env.example` lists every var name the vault needs to inject." All 18 restored into their thematically-correct sections with the same terse inline-comment style as the rest of the file. Closed the loop against recurrence (same pattern as the `alembic check` CI step above): added `tests/test_env_example_completeness.py`, which introspects `Settings.model_fields` at runtime and asserts every alias has a `.env.example` line and vice versa -- verified it actually fails by temporarily deleting one line and confirming the test caught it before restoring | `.env.example`, `tests/test_env_example_completeness.py` |
| Day 13 `[CRITICAL]` — WhatsApp webhook had signature verification but no idempotency, found and fixed this session | CLAUDE.md's production bar states "every webhook handler verifies its signature **and is idempotent**" -- the Shopify webhooks got Day 7's idempotency treatment, but `/webhook/whatsapp` (built later, Day 13/14) never did: zero calls to `claim_webhook_delivery`/`release_webhook_delivery` anywhere in the file. Meta redelivers on anything short of a timely 200, same as Shopify -- unguarded, a redelivered inbound message would be reprocessed in full, including a second free-text ack sent to the real customer and a second courier-waybill enqueue attempt on confirm. Fixed by adding `message_id` to `InboundMessage` (parsed from Meta's own per-message `id`/"wamid", the WhatsApp equivalent of Shopify's `X-Shopify-Webhook-Id`) and claiming/releasing per-message inside `receive_message` -- per-message rather than per-delivery (unlike Shopify) since one webhook POST can legitimately batch more than one distinct message; a failure anywhere in the batch releases every claim made so far, since the whole batch shares one uncommitted session. Same Redis-outage-becomes-a-clean-503 and release-on-failure properties as the Shopify webhooks, mirrored via an identical `_claim_or_503` helper. Live-verified against the real running app (temporary local `WHATSAPP_APP_SECRET`, not committed) and real Redis: sent the identical signed confirm-button payload twice, confirmed the first delivery confirmed the order and logged one message, the second was logged as "Dropped duplicate WhatsApp message delivery", and Postgres showed the order confirmed exactly once with exactly one `whatsapp_message_logs` row -- not two. Test data cleaned up after | `app/webhooks/whatsapp.py`, `app/webhooks/whatsapp_mapping.py`, `tests/test_webhooks_whatsapp.py`, `tests/test_whatsapp_mapping.py` |
| Day 18 `[CRITICAL]` — regulated-category ad copy could reach "ready to use" with no human review, found and fixed this session | CLAUDE.md's production bar: "every AI-generated customer-facing text passes a moderation/review step before going live -- no direct LLM-to-storefront path in regulated categories." Day 8 enforces this for product listings, but Day 18's ad copy pipeline only ever gated on the automated keyword filter (`compliance_status`) -- the model's own comment literally read "COMPLIANT ... ready for Day 19 to use," with zero linkage anywhere to whether the underlying product was in a regulated category. A health/beauty/electronics product's ad headline could pass the keyword filter cleanly and be considered ready to run as a real ad without a human ever seeing it. Fixed by mirroring `Product.requires_full_review`/`reviewed_at` exactly onto `AdCopy` (migration 0010, `nullable=False` from creation this time -- no repeat of the 0009 drift lesson): `ad_copy_tasks.py` now sets `requires_full_review=product.requires_full_review` at creation time; added `ad_copy_repo.list_pending_review`/`mark_reviewed`; added `scripts/approve_ad_copy.py` (`list`/`show`/`approve`), the same CLI-not-HTTP pattern as every other review queue this session. "Ready to actually use" is now `compliance_status == COMPLIANT and (not requires_full_review or reviewed_at is not None)` -- passing the filter alone is no longer sufficient for a regulated product. Live-verified: created a real health-category product with a keyword-clean ad copy draft, confirmed `list`/`show` correctly held it for review despite `COMPLIANT` status, approved it via the real CLI against the real DB, and confirmed the queue cleared. Test data cleaned up after | `app/models/ad_copy.py`, `migrations/versions/20260710_0010_ad_copy_human_review.py`, `app/repositories/ad_copy_repo.py`, `app/tasks/ad_copy_tasks.py`, `scripts/approve_ad_copy.py` |
| Day 13 `[CRITICAL]` — session-window gap found and closed this session | `is_within_session_window`/`decide_outbound_reply_kind` existed as tested pure logic in `whatsapp_state_machine.py` but were never actually called from the real send path: `_send_order_state_ack_async` unconditionally sent the free-text confirm/cancel acknowledgement regardless of Meta's 24h session window, which Meta will simply reject once a customer's last inbound message is more than 24h old (a real risk on any long Celery retry storm or extended worker outage). No approved Meta template exists for a state-change ack (only the initial `order_confirmation_cod` template is pre-approved), so there is no safe fallback send to attempt. Fixed by gating the send on `is_within_session_window(order.last_customer_message_at, now=...)`: outside the window (including the `last_customer_message_at is None` case, which is treated as outside, not "always allowed"), the send is skipped and a `guardrails.alerting` WARNING is recorded via the existing Day 26 `record_guardrail_alert` choke point instead of attempting a doomed send that would just retry and fail identically forever. Live-verified against the real Celery worker and real Postgres: created a real order with `last_customer_message_at` 30 hours in the past, confirmed the ack was skipped, the WARNING alert was persisted as a `GuardrailAlert` row, and nothing was written to `whatsapp_message_logs`; then updated the same order's `last_customer_message_at` to now and confirmed the normal within-window path still proceeds, failing only at the expected/genuine "WhatsApp credentials not configured" step with a legitimate Celery retry scheduled — not a bug. Test-only fixture drill data cleaned up after. | `app/tasks/whatsapp_tasks.py`, `app/services/whatsapp_state_machine.py` (pre-existing), `tests/test_whatsapp_tasks.py` |
| Day 15 — multi-vendor split-shipment router, fully wired | Groups an order's line items by vendor (Shopify supplies vendor per line item natively) into fulfillment groups; recalculates profitability charging the courier fee once per shipment, not once per order; unknown per-item cost reports net profit as indeterminate (`None`), never a silent zero | `app/services/split_shipment.py`, `app/repositories/order_line_item_repo.py`, wired into `app/webhooks/shopify.py` |
| Day 16 — real concurrency stress suite | Fires genuinely concurrent requests (`httpx.ASGITransport`, real Postgres/Redis, `asyncio.gather`) at the live app: duplicate webhook-delivery races, blacklisted-phone floods, near-duplicate-checkout races, mixed valid/malformed batches, and a full create→confirm→RTO lifecycle | `tests/test_stress_domestic_gateway.py` |
| Day 24 — RTO financial daemon | Recomputes an order's profitability when a courier reports it returned to origin (penalty subtracted from the Day 15 number, `None` stays `None`) and feeds the phone into the Day 12 blacklist, closing that loop. No HTTP trigger yet -- Day 22 courier webhooks are BLOCKED-ON-HUMAN, and this app has no admin-auth story, so an unauthenticated "mark any order RTO" route isn't a shortcut worth taking | `app/services/rto_financial.py`, `order_repo.mark_rto` |
| Day 24 `[CRITICAL]` — RTO penalty had no financial ceiling, found and fixed this session | CLAUDE.md's production bar: "every ... financial formula (pricing, RTO penalties) has an explicit, testable ceiling." Pricing already had one (fixed multipliers); `apply_rto_to_order` didn't -- it applied whatever `rto_penalty` a courier reported directly to `estimated_net_profit` with no bounds check, so a parsing bug or corrupted courier response could silently corrupt the profitability model with an arbitrary number (there's no real trigger yet to have caught this via production data, but the trigger's absence is exactly why the ceiling needs to already be correct once one lands). Added `guardrails.is_rto_penalty_plausible` (deliberately not a strict 150-250 PKR range check -- the roadmap's range is typical, not a hard rule, and couriers legitimately vary by weight/zone -- it only catches negative values and order-of-magnitude outliers). `apply_rto_to_order` now always records the return-to-origin event (order status, repeat-offender blacklist -- that part is true regardless of the penalty figure's correctness) but clips an implausible penalty to `[0, max_plausible]` before applying it financially, firing a CRITICAL guardrail alert either way so a human knows to reconcile the real figure. Verified against a real Postgres: a 50000 PKR reported penalty was clipped to the 1000 ceiling with a persisted alert row; a -25 PKR penalty was clipped to 0; a normal 200 PKR penalty passed through unclipped with no alert fired | `app/services/guardrails.py`, `app/services/rto_financial.py`, `tests/test_guardrails.py`, `tests/test_repositories.py` |
| Day 8 — AI enrichment, wired to the real Claude SDK | Structured output via `client.messages.parse` (claude-sonnet-5), narrow draft schema re-validated into the full contract, refusal/validation/transient error handling, hard daily spend cap enforced in Redis before every call | `app/ai/enrichment_client.py`, `app/ai/spend_tracker.py`, `app/schemas/enrichment.py` |
| Day 8 `[HIGH]` — sampled human review queue for non-regulated listings | A genuinely missed gap found this session: only the "100% review for regulated categories" half of Day 8's review-queue requirement was ever built (`requires_full_review`); the "sampling AI listings" half — spot-checking a fraction of *every other* listing before it goes live — never existed, so non-regulated products always skipped review entirely. Fixed: a configurable sample rate (default 10%) rolled once per product, reusing the same `mark_pending_review` hold as the regulated-category gate. Live-verified both branches against the real pipeline: a forced 100% sample rate correctly held a non-regulated HOME-category product in Draft; a forced 0% rate correctly let it proceed past the gate to a (real, expected) publish attempt | `app/services/review_sampling.py`, wired into `app/tasks/product_pipeline.py` |
| Day 8 `[HIGH]` — review-approval/resume mechanism | Closes the dead-end this session's own STATUS.md flagged after the sampling fix above: a product held in Draft (either review gate) previously had no path back to Active. `scripts/approve_reviewed_product.py approve <product_id>` sets `reviewed_at` and resumes the pipeline from *after* enrichment straight through to publish — never re-calls Claude (the product's already enriched; re-enriching would waste real spend and could produce a different draft than what was actually reviewed). Required extracting the post-enrichment half of the pipeline (quality filter → pricing → review gate → publish) into a function shared by the normal fresh-webhook path and this resume path, reading enrichment output off the `Product` row itself rather than a separately-parsed object. A CLI script, not an HTTP endpoint, per the established Day 29 RBAC precedent. Live-verified end-to-end: drove a real HEALTH-category product through the real pipeline into a review hold, then ran the actual script against it — confirmed enrichment was genuinely skipped (reached the publish step directly) and only failed at the expected unconfigured-Shopify-credentials step | `app/repositories/product_repo.py::mark_reviewed`, `app/tasks/product_pipeline.py::resume_reviewed_product_async`, `scripts/approve_reviewed_product.py` |
| Day 8 `[HIGH]` — review queue visibility + reject path + content inspection | Found by continuing the audit three times in a row after the sampling fix, each pass revealing the review workflow was still incomplete: (1) `list` -- a "queue" a human can't see isn't a queue. (2) `reject <product_id> "<reason>"` -- a review workflow with no way to say "no" isn't complete, reuses the already-tested `mark_deleted` (a rejection and a quality-filter deletion mean the same thing operationally: never goes live). (3) `show <product_id>` -- `list`'s one-line summary (id/category/title) isn't enough to actually judge a listing; a reviewer needs the real generated bullet points, SEO terms, and source images before deciding, not just a title. Live-verified all three end-to-end against real held products, including confirming `show` prints the exact bullet points/images/price a reviewer would need | `app/repositories/product_repo.py::list_pending_review`, `app/tasks/product_pipeline.py::reject_reviewed_product_async`, `scripts/approve_reviewed_product.py` |
| Day 3 + Day 9 — pricing formulas | International margin floor, domestic pricing with PKR rounding, Decimal-safe | `app/services/pricing.py` |
| Day 9 — quality filters | Auto-delete on missing images / trademarked keywords, wired into the publish pipeline | `app/services/quality_filters.py` |
| Day 10 — unified publishing pipeline | Celery task chaining enrichment → quality filter → pricing → human-review gate (regulated categories) → Shopify Admin GraphQL publish (title/description/tags + a separate variant price mutation), exponential backoff on 429/5xx | `app/tasks/product_pipeline.py`, `app/integrations/shopify_admin.py`, `app/core/retry.py`, `app/core/celery_app.py` |
| Day 12 — fraud/dedup engine, fully wired | Levenshtein dedup + phone-blacklist check now backed by a real Redis rolling window (sorted set) and the Postgres blacklist table, called from `/webhook/order-created` | `app/services/fraud.py`, `app/services/fraud_window.py`, `app/repositories/blacklist_repo.py` |
| Day 8 [CRITICAL] / Day 20 / Day 21 — guardrails | Claude spend cap, ad spend cap, ROAS floor, stockout circuit breaker, chargeback ratio ceiling, ad account concentration check | `app/services/guardrails.py` |
| Day 27 (pulled forward) — CI | GitHub Actions running pytest against real Postgres + Redis service containers, migrations applied before the suite | `.github/workflows/ci.yml` |
| Day 18 — keyword blacklist interceptor & ad copy generation, fully wired | Restricted-terms filter on Claude-generated ad headlines/copy (health claims, engagement bait, personal-attribute call-outs — a distinct list from Day 9's trademark filter, since it guards ad-account-suspension risk, not storefront IP risk), sharing the same word-boundary-safe keyword matcher; automatic generate → check → rewrite loop bounded by `ad_copy_max_rewrite_attempts`, falling back to `needs_review` if every rewrite still violates; enqueued automatically right after a product goes live in the Day 10 publish pipeline | `app/services/ad_copy_filter.py`, `app/services/keyword_matching.py`, `app/ai/ad_copy_client.py`, `app/repositories/ad_copy_repo.py`, `app/tasks/ad_copy_tasks.py` |
| Day 11 — real-time inventory & price sync daemon, fully wired | Celery-beat fan-out (every `INVENTORY_SYNC_POLL_INTERVAL_HOURS`, default 6h) polls the supplier API per ACTIVE product through a generic REST supplier client, throttled by a Redis token-bucket (optimistic WATCH/MULTI, safe under concurrent workers); recomputes the listed price from the Day 3/Day 9 formulas on a cost change, pushes price/availability changes to Shopify (DRAFT on stock-out, ACTIVE on restock), and fails over a product from the primary to the Day 3 [HIGH] backup supplier after `inventory_sync_max_consecutive_failures` consecutive sync failures | `app/services/token_bucket.py`, `app/services/token_bucket_redis.py`, `app/services/inventory_sync.py`, `app/integrations/supplier_client.py`, `app/tasks/inventory_sync_tasks.py`, `product_repo.list_active_products_for_sync`/`apply_inventory_sync`/`set_supplier_source` |
| Day 11 `[CRITICAL]` — the most consequential missing ceiling this session: supplier-reported cost had no plausibility check at all | Of every "financial formula has no ceiling" gap found this session (RTO penalty, courier fee), this is the most dangerous: Day 11's price recomputation is the *only* one of the three that's actually live and fully automated end-to-end with zero human review -- a supplier-reported cost flows straight through `calculate_domestic_price`/`calculate_international_price` into a real `ShopifyPublisher.update_price` call against the live storefront, every 6h, for every active product, unlike Day 8's initial-publish path (which has the review-sampling/regulated-category gate) or the still-dormant RTO/courier fixes. A single corrupted or buggy supplier API response could have silently overwritten a real live price with no one ever seeing it. Added `guardrails.is_supplier_cost_change_plausible` -- deliberately a *relative*-change ceiling (default 5x in either direction), not an absolute one, since a legitimate cost range varies enormously by product ($2 item vs. $200 item) and Day 11's whole point is that costs genuinely change over time; it catches an implausible *jump*, not gradual real market movement. `_sync_single_product_async` now checks this before computing anything: an implausible jump distrusts the *whole* snapshot for that cycle (not just the cost) and skips it entirely -- nothing on the product row is touched, so a bad value never becomes the baseline the next cycle's comparison builds on -- firing a CRITICAL `supplier_cost_change_implausible` alert. A `previous_cost <= 0` case (e.g. the very first sync) only applies the absolute non-negative floor, since there's no real prior value to compare a *change* against | `app/services/guardrails.py`, `app/tasks/inventory_sync_tasks.py`, `tests/test_guardrails.py`, `tests/test_inventory_sync_tasks.py` |
| Day 7 `[CRITICAL]` — a real bug in this session's *own* requeue-sweep fix, found by a deeper self-review pass | Prompted by an explicit request to re-scrutinize this session's own fixes (not just the original codebase) for correctness: `_run_pipeline` had (and always had) no guard checking a product was still `PENDING_ENRICHMENT` before running -- harmless before this session, since Shopify's own webhook idempotency (Day 7) meant `process_product_created.delay()` was only ever called once per product. But the requeue-stale-enrichment sweep this session added is the *first* code path that deliberately fires a second `.delay()` for a product still sitting unstarted -- if a worker backlog ever let the original enqueue and a later sweep-triggered re-enqueue both eventually run, a product could be enriched (and re-published) twice: real duplicate Claude spend, and a live Shopify listing silently overwritten with a second, possibly different, AI-generated title/price. Fixed with the same idempotency-guard shape already used elsewhere in this codebase (`_generate_waybill_async`'s `waybill_number is not None` check): `_run_pipeline` now returns early, logging a clean "skipping duplicate run", if the product's status isn't `PENDING_ENRICHMENT` when the task actually starts. Live-verified against the real running worker: enqueued `process_product_created` a second time for a real, already-`ACTIVE` product and confirmed it logged the skip message and succeeded with no Claude call attempted, instead of the pre-fix behavior (a doomed "ANTHROPIC_API_KEY not configured" retry loop) | `app/tasks/product_pipeline.py`, `tests/test_product_pipeline_task.py` |
| Day 11/22 `[HIGH]` — the two *live* financial ceilings added this session weren't configurable, found by the same deeper self-review pass | The codebase's own established convention (e.g. `assert_within_spend_cap` reading `settings.claude_daily_spend_cap_usd` and passing it into the pure `should_halt_for_spend_cap`) is that a *live* orchestration layer sources its threshold from `Settings`, not a hardcoded default -- every other business threshold in this app follows this. This session's courier-fee and supplier-cost-change ceilings (both on already-live code paths, unlike the still-dormant RTO ceiling, which correctly keeps a plain default per the same convention applied to not-yet-wired guardrails) were the only ones that didn't: `courier_tasks.py` even hardcoded the clip value `1000` a second time, duplicating (not sourcing from) the guardrail's own default. Added `COURIER_FEE_MAX_PLAUSIBLE_PKR`/`SUPPLIER_COST_CHANGE_MAX_MULTIPLE` to `Settings` and `.env.example`, wired both task orchestration layers to read and pass them explicitly. Added tests using a deliberately *different* value than the guardrail's own default (300 vs. 1000; 2x vs. 5x) specifically because the original tests' fake-settings values happened to equal the hardcoded defaults, so they couldn't have caught a bug where `settings` was silently ignored -- these new tests would fail if that regressed | `app/core/config.py`, `.env.example`, `app/tasks/courier_tasks.py`, `app/tasks/inventory_sync_tasks.py`, `tests/test_courier_tasks.py`, `tests/test_inventory_sync_tasks.py` |
| Day 18 `[CRITICAL]` — a second, distinct ad-copy review gap missed by this session's *own* earlier fix, found by continuing the deeper self-review pass | `AdCopyComplianceStatus.NEEDS_REVIEW`'s own docstring says "a human must write this one" -- a draft that exhausted rewrite attempts and still violates the keyword filter. This session's earlier ad-copy fix built real review-queue infrastructure (`list_pending_review`, a CLI) but scoped it only to the regulated-category gate (`requires_full_review`), leaving `NEEDS_REVIEW` drafts -- for *any* product, regulated or not -- with zero visibility anywhere, exactly as before that fix. Extended `list_pending_review` to surface both reasons; added `ad_copy_repo.rewrite_and_mark_reviewed` and a new `scripts/approve_ad_copy.py rewrite <id> "<headline>" "<body>"` action for a human to submit replacement copy, re-checked against the same `check_ad_copy_compliance` filter the automated rewrite loop uses -- a still-violating human submission is refused and not saved, not silently accepted. `approve` now explicitly refuses a `NEEDS_REVIEW` draft (approving compliance-violating text as-is would defeat the filter) and points to `rewrite` instead. Live-verified against a real non-regulated product's real `NEEDS_REVIEW` ad copy row: `list` correctly surfaced it (previously invisible), `approve` was correctly refused, a still-violating rewrite attempt was correctly refused and not saved, and a genuinely compliant rewrite was saved and cleared the queue -- confirmed in Postgres afterward. Test data cleaned up after | `app/repositories/ad_copy_repo.py`, `scripts/approve_ad_copy.py`, `tests/test_repositories.py`, `tests/test_approve_ad_copy_script.py` |
| Day 13 `[CRITICAL]` — a genuine bug in this session's *own* WhatsApp idempotency fix: shared batch commit meant an earlier message's already-enqueued ack could survive a rolled-back transaction | The idempotency fix's own batch design was the bug: all messages in one webhook POST shared *one* session and *one* commit at the very end, but each message's Celery enqueue (`send_order_state_ack.delay`, possibly `generate_waybill_for_order.delay`) happened *inside* the per-message loop, before that shared commit. If message 2 in a batch failed, message 1's DB write (e.g. `mark_confirmed`) got rolled back with the whole transaction -- but message 1's ack had *already been enqueued for real*, meaning a customer could receive a "your order is confirmed" WhatsApp message while the order stayed `PENDING_CONFIRMATION`, and the exception handler released *every* claim in the batch, so Meta's retry would reprocess message 1 too and enqueue a *second*, duplicate ack. Confirmed by re-reading how the Shopify webhooks actually avoid this exact class of bug: they commit *before* enqueuing, and only ever handle one resource per delivery, so there's no shared-transaction risk across multiple units of work. Restructured to match: `_handle_inbound_message` now only does DB writes and returns what to enqueue instead of calling `.delay()` itself; each message gets its own claim + session + commit, and only *after* that commit succeeds does `_enqueue_reply_tasks` fire -- one independent, atomic unit of work per message, exactly like Shopify's per-resource pattern. A failure on message 2 now only rolls back and releases message 2's claim; message 1's already-committed, already-enqueued work is completely unaffected. Verified with a new regression test constructing a real two-message batch where the second message's `mark_confirmed` fails: message 1's ack enqueues exactly once and its idempotency claim stays claimed, while message 2's claim is released for a legitimate retry | `app/webhooks/whatsapp.py`, `tests/test_webhooks_whatsapp.py` |
| Module 1 (new, autonomous product discovery — Phase 1 of a 10-module request) — fully wired into the existing pipeline | User requested a much larger autonomous-ecommerce spec (10 modules: discovery, enrichment, pricing, creative, publishing, order automation, customer automation, background services, dashboard, architecture); explicitly scoped to Phase 1 (discovery) after clarifying that the existing human-review gates stay in place (CLAUDE.md's production bar isn't being relaxed) and the dashboard extends the existing CLI, not a new authenticated web surface. A `TrendProvider` ABC (`app/integrations/trend_providers.py`) mirrors the established `SupplierClient`/`CourierClient` pattern: real generic-REST-shape clients for CJdropshipping/AliExpress (placeholder endpoint schemas pending verified accounts, same situation as AutoDS/Trax/PostEx), a genuinely working `GoogleTrendsProvider` via the `pytrends` library (real public Trends data, not a scrape -- gated behind an explicit opt-in setting so an unconfigured background task never silently calls a real external Google endpoint), and `TikTokTrendProvider`/`PinterestTrendsProvider`/`AmazonBestSellersProvider` as documented `NotImplementedError` stubs (no legitimate public API exists for any of the three -- see new BLOCKED-ON-HUMAN #14 below). `app/services/product_discovery.py` scores candidates 0-100 (a configurable weighted sum over only the fields a provider actually reports -- never fabricating popularity/demand/reviews a provider didn't supply) and rejects copyrighted/branded/prohibited candidates via the same `find_matching_keyword` matcher Day 9/18 already use. The `discover_trending_products` Celery-beat task feeds every accepted candidate into the **unchanged** Day 8-10 pipeline (enrichment, quality filter, both review gates, publish) via the same `process_product_created.delay()` call the Shopify webhook already makes -- discovery only changes how the `Product` row is created. Closed a real architectural gap this required: `ShopifyPublisher.publish_product` only ever did a `productUpdate` (every existing product was already on Shopify via AutoDS); added `create_product` (`productCreate`) for a genuinely new product, gated on a new `Product.needs_shopify_product_creation` flag (default `False`, so every existing/webhook-sourced product is completely unaffected). Live-verified against the real running app: created a real discovery-sourced `Product` row, enqueued the real `process_product_created` task, and confirmed it correctly entered the existing pipeline (including this session's own duplicate-processing guard) and failed only at the expected/genuine "ANTHROPIC_API_KEY not configured" step -- and confirmed the new `business_dashboard.py discovery` subcommand correctly showed the real accepted count. Test data cleaned up after | `app/integrations/trend_providers.py`, `app/services/product_discovery.py`, `app/tasks/product_discovery_tasks.py`, `app/repositories/product_repo.py::create_discovered_product`, `app/repositories/dashboard_repo.py`, `app/integrations/shopify_admin.py::create_product`, `app/tasks/product_pipeline.py`, `app/models/product.py`, `migrations/versions/20260710_0011_product_discovery_origin.py`, `scripts/business_dashboard.py` |
| Day 25 (pulled forward, [CRITICAL]) — failover drill + launch-volume stress test | Live chaos-tested against the real app: Postgres outage, Redis outage, and a Celery worker SIGKILLed mid-task, each confirmed to degrade safely and recover cleanly. Found and fixed three real bugs in the process (see below) — a webhook idempotency-claim leak, an unhandled retry-exhaustion exception, and a lost-update race on a failure counter. Also extended the Day 16 stress suite to the roadmap's actual target volume: 50 simultaneous international + 50 domestic orders in one interleaved wave, all correctly accepted, market-tagged, and risk-clear | `app/core/idempotency.py`, `app/services/fraud_window.py`, `app/webhooks/shopify.py`, `app/integrations/shopify_admin.py`, `app/integrations/supplier_client.py`, `app/repositories/product_repo.py`, `app/core/celery_app.py`, `tests/test_stress_domestic_gateway.py::TestFullVolumeConcurrentLaunch` |
| Day 28 [HARDENING] — disaster recovery runbook, rehearsed not just written | Documents the Day 25 drill as an actual runbook: what each failure mode looks like from the outside, what recovers automatically vs. needs a human, the three bugs found and fixed, residual risks (Shopify's finite webhook retry window, no order-reconciliation job), and exact commands to re-rehearse the drill | `RUNBOOK.md` |
| Day 29 [HARDENING] — security review | Dependency audit via `pip-audit` found 9 known CVEs (all in transitive `starlette` via a stale `fastapi` pin, plus one in `pytest`) — fixed by upgrading `fastapi` 0.115.6→0.139.0 (pulls patched `starlette` 1.3.1) and `pytest`/`pytest-asyncio` to 9.0.3/1.4.0, re-audited clean, full suite + a live webhook request re-verified against the new pins. Confirmed the CLAUDE.md "no card data touches our servers" claim holds (no Stripe/PayPal client code exists yet, no payment fields on any model, no webhook handler logs a raw request body). RBAC review: exactly 5 HTTP routes exist total (`/health` plus 4 webhook routes), every one either safe-to-be-public or HMAC-signature-verified against Shopify/Meta — zero admin-facing surfaces exist, consistent with Day 24's deliberate choice to keep RTO-marking out of HTTP | `requirements.txt` |
| Day 26 [HARDENING] — guardrail alerting, credential-free half | Every guardrail breach now flows through one choke point (`record_guardrail_alert`): a structured, severity-tagged log line always, plus a durable `guardrail_alerts` Postgres row when a DB session is available. Wired into the two guardrails that actually have a live caller today — the Claude daily spend cap (CRITICAL, logs only, no session at that call site) and the Day 11 stockout circuit breaker (WARNING, persisted, same "went out of stock" condition Day 20 will use to pause an ad set once ad accounts exist). The other three guardrails (ROAS floor, chargeback ceiling, ad account concentration) have no caller yet — Day 19-21's ad-network integration is what will call them — and get the same treatment once that lands. Real paging (PagerDuty/Opsgenie) needs an account and stays BLOCKED-ON-HUMAN; this makes wiring one in later a one-line change to `app/services/alerting.py`, not an audit of every guardrail call site | `app/models/guardrail_alert.py`, `app/repositories/guardrail_alert_repo.py`, `app/services/alerting.py`, wired into `app/ai/spend_tracker.py` and `app/tasks/inventory_sync_tasks.py` |
| Day 30 [HARDENING] — business operations dashboard, credential-free half | Orders-by-status, RTO rate (RTO / (confirmed + fulfilled + RTO), never diluted by never-shipped pending/cancelled/held orders), and recent guardrail alert counts, all computed from real Postgres data. ROAS, chargeback rate, and the *actual* cash float are explicit `Metric(value=None, unavailable_reason=...)` placeholders naming the exact blocking item, never a fabricated 0 — the same convention `estimated_net_profit` already established. Deliberately a CLI script (`scripts/business_dashboard.py`), not a new HTTP endpoint: Day 29's RBAC review found zero admin-facing HTTP surfaces on purpose, and exposing internal business metrics unauthenticated would undo that finding the same day it was made | `app/services/dashboard.py`, `app/repositories/dashboard_repo.py`, `scripts/business_dashboard.py` |
| Day 2 [CRITICAL] — rate-limit middleware (the piece never actually built) | `ShopifyPublisher` now consumes a Redis token bucket slot (reusing Day 11's generic `token_bucket.py`/`token_bucket_redis.py`) before every outbound Admin API call, throttling proactively instead of only reacting to Shopify's own 429s after the fact. A denied slot raises `RetryableError`, reusing the exact same retry-with-backoff machinery a real 429 already goes through. Capacity/refill are deliberately conservative placeholders (Shopify's real limit is cost-point-based, not requests/sec, and can't be tuned precisely without a real store, #5 BLOCKED-ON-HUMAN) | `app/integrations/shopify_admin.py`, `app/core/config.py`, wired into `app/tasks/product_pipeline.py` and `app/tasks/inventory_sync_tasks.py` |
| Day 22 — courier API integration, fully wired | A WhatsApp-confirmed COD order automatically enqueues a waybill booking through a generic Trax-then-PostEx REST client (same "stub the external client, build everything real around it" pattern as Day 11's supplier client). A courier failure (including genuinely unconfigured credentials, the actual state today) emits a CRITICAL guardrail alert — a confirmed order with no shipment booked is a real operational emergency, not a background sync miss — and returns cleanly rather than retry-storming. Idempotent on our side: a redelivered task skips booking a second waybill if `order.waybill_number` is already set. `courier_fee` on the order is only ever populated by a courier's real quoted fee at booking time, distinct from the Day 9 pricing-time estimate | `app/integrations/courier_client.py`, `app/tasks/courier_tasks.py`, `order_repo.apply_courier_waybill`, wired into `app/webhooks/whatsapp.py`'s confirm path |
| Day 22 `[CRITICAL]` — courier-quoted fee had no financial ceiling either, found and fixed this session | Same audit pass as Day 24's RTO penalty ceiling, applied one layer over: `CourierWaybillResult.quoted_fee` (a courier-reported PKR figure) flowed straight into `order.courier_fee` via `apply_courier_waybill` with zero plausibility check -- a parsing bug or corrupted courier response could silently corrupt the profitability model the exact same way an unguarded RTO penalty could. Added `guardrails.is_courier_fee_plausible` (same shape as `is_rto_penalty_plausible` -- not a strict range check against the 200 PKR placeholder default, just a ceiling against negative/order-of-magnitude-outlier values). `_generate_waybill_async` now clips an implausible `quoted_fee` to `[0, 1000]` before applying it and fires a CRITICAL `courier_fee_implausible` alert -- the waybill itself is still recorded either way, since the booking is real regardless of whether the quoted fee is trustworthy. `quoted_fee=None` (a courier response that legitimately doesn't return one) is correctly left untouched, not treated as implausible | `app/services/guardrails.py`, `app/tasks/courier_tasks.py`, `tests/test_guardrails.py`, `tests/test_courier_tasks.py` |
| Day 21 `[HIGH]` — ad account suspension contingency runbook | A real, actionable runbook grounded in already-built/tested guardrail logic (`find_overconcentrated_ad_accounts`, `evaluate_chargeback_ratio`) and the Operational Rules in `CLAUDE.md`: detection signals, immediate response (confirm/pause/redirect budget/appeal), and follow-up. Honestly scoped as *unrehearsed* (no real ad account exists yet to rehearse against) and clearly separates codebase-verified guardrails from general ad-platform practice that needs re-verification once #11 unblocks — unlike `RUNBOOK.md`'s infra drills, this one is a first draft, not a rehearsed procedure | `AD_ACCOUNT_SUSPENSION_RUNBOOK.md` |
| P0.4 `[CRITICAL]` — order PII retention/deletion procedure | A genuinely missed gap found this session: WhatsApp transcripts already had a real deletion timer (Day 14), but checkout PII (`customer_phone`/`address_line`) on `orders` had none. Daily Celery-beat task scrubs (not deletes — financial/accounting fields like `subtotal`/`rto_penalty`/`estimated_net_profit` are retained for bookkeeping) PII on orders that are both terminal (fulfilled/cancelled/RTO) *and* past the retention window (default 180 days) — an order still pending/confirmed/held keeps its real contact info regardless of age. Naturally idempotent (already-scrubbed rows are never re-selected). Caught and fixed a real SQLAlchemy bug while testing: the ORM-enabled bulk UPDATE's default "evaluate" session-sync strategy was incorrectly writing the SET values onto an in-memory object whose row the DB-level WHERE clause correctly hadn't matched — fixed with `execution_options={"synchronize_session": False}` | `app/repositories/order_repo.py::scrub_expired_order_pii`, `app/tasks/order_retention_tasks.py` |
| P0.4 `[CRITICAL]` / Day 1 — on-demand data subject request (DSR) fulfillment | The other half of P0.4, distinct from the automatic age-based timer above: an explicit erasure/export request shouldn't wait for the retention window. Finds every Order/WhatsApp message for a phone number regardless of age; erases terminal orders immediately but refuses still-active ones with a clear reason (data may be needed to complete an in-progress transaction) rather than silently skipping them, so a human knows to follow up once the order resolves — confirmed live that re-running after the order later resolves picks it up correctly. Export mode returns a JSON-serializable dict of everything found, for data-access/portability requests. A CLI script, not an HTTP endpoint, for the same reason as `scripts/business_dashboard.py` (Day 29's zero-admin-surfaces finding) — the public-facing intake *form* itself still needs a real storefront (#5), this is only the fulfillment step | `app/services/data_subject_requests.py`, `app/services/dsr_orchestration.py`, `scripts/process_data_subject_request.py` |

Everything above is either pure logic, signature-verified routing, or
verified against a real Postgres/Redis — including a full live pass (real
Postgres/Redis/Celery worker, HMAC-signed requests through the actual
FastAPI app) covering every product-pipeline, WhatsApp, and split-shipment
branch: quality filter deletion, regulated-category review hold, both
pricing formulas, Claude spend-cap short-circuit, `enrichment_max_attempts`
exhaustion, RTO-blacklist hold, WhatsApp confirm/cancel (button + Roman
Urdu free text), HITL routing on low confidence, orphaned-message
handling, a high-risk-hold order correctly never getting a confirmation
template, the scheduled transcript purge, single- and multi-vendor
profitability math (verified against hand-computed expected values), the
indeterminate-cost case correctly reporting `None` instead of a wrong
number, dedup/blacklist/isolation holding under genuine concurrency
(5 consecutive re-runs, no flakes), and the RTO penalty correctly
recomputing profit and blacklisting the phone. The full migration chain
(0001→0004) was also verified from a completely fresh database. One real
bug caught while writing the stress suite itself: a test address that
differed from a prior run's leftover row by only a short numeric suffix
still measured ~0.85 Levenshtein similarity -- right at the fraud engine's
threshold -- so it intermittently (and correctly, per the fraud engine)
got flagged as a duplicate; fixed by dominating the string with a
high-entropy random token instead of a short suffix. None of this
requires a live *third-party* credential (Anthropic/Shopify/Meta) to be
correct — the enrichment client, Shopify publisher, and WhatsApp client
are all unit- and live-tested against mocked/absent-credential
boundaries, which is the actual BLOCKED-ON-HUMAN state today. It needs
real credentials to run end-to-end against the real Claude API, a real
Shopify store, and real Meta infra.

Day 18's ad copy generate→check→rewrite loop was also driven end-to-end
against the real Postgres/Redis/Celery worker (Claude client faked, same
reasoning as above) across all three outcome branches: compliant on the
first draft, one violating draft successfully rewritten to compliant, and
a product whose drafts keep violating through every rewrite attempt
correctly landing in `needs_review` with `rewrite_attempts` at the
configured ceiling. Building this filter also surfaced the same
substring-containment bug class as Day 12's WhatsApp classifier, this
time in Day 9's trademark quality filter (`"apple"` matching inside
`"pineapple"`); fixed by extracting a shared word-boundary-safe matcher
(`app/services/keyword_matching.py`) now used by both filters, with
regression tests added for the false-positive case.

Day 11's inventory sync daemon was likewise driven end-to-end against
the real Postgres/Redis/Celery worker (supplier client + Shopify
publisher faked, same reasoning as above) across four scenarios: a
supplier cost increase correctly recomputing and pushing a new listed
price, a zero-stock snapshot correctly flipping a product to DRAFT on
Shopify, three consecutive simulated primary-supplier failures correctly
flipping `supplier_source` to `backup` (and resetting the failure
counter), and a not-yet-priced product correctly skipping the Shopify
price push entirely. The fan-out candidate list was verified to include
only ACTIVE, previously-published products. The real Celery task was
also driven through the live worker (not just the direct function call)
with genuinely unconfigured AutoDS credentials, confirming it logs a
clear "not configured" error, records the failure, and completes
cleanly — the actual BLOCKED-ON-HUMAN state today — rather than
crashing the worker or retry-storming.

Day 25's failover drill (pulled forward) ran three chaos scenarios
against the live app -- real `docker compose stop`, real `kill -9` on
the Celery worker process, real signed HTTP requests through the actual
FastAPI app -- and found three genuine bugs, all fixed and covered by
regression tests:

1. **Idempotency-claim leak.** Both webhook routes claimed the Redis
   idempotency key *before* writing to Postgres, but never released it
   on failure. A Postgres outage between the claim and the commit left
   the key poisoned for its full 24h TTL even though nothing was
   processed -- Shopify's retry of that exact delivery would be
   silently dropped as a duplicate, permanently losing the product/order.
   The order-created route had a second instance of the same bug: its
   fraud dedup window records the candidate unconditionally, before
   persistence, so a retry would also match against its own
   never-persisted attempt and get incorrectly flagged as a duplicate.
   Fixed with a compensating rollback (`release_webhook_delivery`,
   `remove_recorded_order`) on any failure between claim and commit.
   Live-verified: stopped Postgres, sent a webhook, got a clean 503,
   confirmed both Redis entries were released, restarted Postgres,
   resent the identical delivery, confirmed it processed for real (not
   dropped, not misflagged) and landed correctly in the database.
2. **Unhandled retry-exhaustion exception.** `retry_with_backoff`
   re-raises the last `RetryableError` once it exhausts all attempts --
   but both `ShopifyPublisher._post_graphql` (pre-existing, Day 10) and
   the new `HttpSupplierClient.fetch_snapshot` let that bare
   `RetryableError` escape uncaught, instead of converting it to their
   own domain error (`ShopifyAdminError` / `SupplierClientError`) the
   way every other failure path in those clients does. A sustained
   outage (not just a transient blip that recovers within the retry
   budget) crashed the Celery task outright instead of being handled
   gracefully. Caught live: killing the worker mid-retry against a
   deliberately unreachable host surfaced the exact unhandled
   `RetryableError` traceback in the Celery log. Fixed by wrapping each
   client's `retry_with_backoff` call and re-raising as its own domain
   error; regression tests added for both clients.
3. **Lost-update race on the failure counter.** With the fix above in
   place, a redelivered task racing its own still-running original
   invocation (an artifact of choosing too short a Redis
   `visibility_timeout` relative to how long the task actually took)
   exposed that `record_inventory_sync_failure` did a read-then-write on
   the ORM attribute -- two concurrent executions both read the same
   starting count and each wrote back count+1, silently losing one
   increment. Fixed with an atomic SQL `UPDATE ... SET x = x + 1
   RETURNING x` instead; a dedicated concurrency regression test
   (`tests/test_inventory_sync_concurrency.py`) fires 10 genuinely
   concurrent increments against a real row and asserts the final count
   is exactly 10.

Also added: `broker_transport_options={"visibility_timeout": ...}`
(`CELERY_VISIBILITY_TIMEOUT_SECONDS`, default 600s) -- kombu's Redis
transport has no way to detect a dead consumer the way a real AMQP
broker does, so it only redelivers an unacked message once this
elapses. The un-configured default is 3600s (1 hour), four times longer
than this app's own `task_time_limit` (300s) -- a worker crashing
mid-task would leave that task un-retried for up to an hour. 600s gives
comfortable margin above `task_time_limit` without prematurely
redelivering a still-legitimately-running task. Live-verified with a
deliberately short 15s timeout for the drill itself: killed the worker
mid-retry, confirmed a fresh worker picked the orphaned task back up
immediately, and confirmed the eventual failure was recorded exactly
once. `/health` and the full test suite were confirmed green after
every step of the drill, and all test data was cleaned up afterward.

Extending Day 16's stress suite to Day 25's actual target volume (50
simultaneous international + 50 domestic orders, interleaved into one
real wave via `asyncio.gather`, each a genuinely distinct customer)
caught one more real thing, this time in the *test* rather than the
app: the first attempt generated each address as a shared prefix plus a
bare loop index (`"...address 5"` vs `"...address 42"`), and nearly all
100 orders came back flagged as duplicates of each other. Measured
similarity was ~0.95 -- comfortably over the fraud engine's 0.85
threshold -- because a trailing 1-2 digit index isn't enough entropy
against a ~40-character otherwise-identical string, the exact same
mistake (and fix: a per-item high-entropy random token, not a short
suffix) already documented from Day 16. With that fixed, all 100 orders
came back `clear`, correctly market-tagged, and persisted exactly once.

That run also surfaced a real, worth-tracking architectural
characteristic (not a bug, and not blocking): `check_and_record_order`'s
Redis rolling window has no size cap, only a time cap (10 minutes) --
re-running the 100-order stress test repeatedly within that window
measured the batch's wall-clock time growing from ~4.5s (clean window)
to ~26s (with ~636 accumulated entries from prior runs still in the
window), because every new order's dedup check does a full linear
Levenshtein scan against *everything* in the last 10 minutes, not just
the current batch. At current dropshipping-scale order volume this is
a non-issue; flagged here as a Day 26 [HARDENING] / scale-readiness
watch item if sustained order volume ever climbs into the hundreds
within a single 10-minute window.

Day 29's dependency-fix pins (`fastapi` 0.139.0, `pytest`/`pytest-asyncio`
9.0.3/1.4.0) were live-verified, not just test-suite-verified: the app
was restarted on the new versions and a real signed webhook request
confirmed to still process end-to-end before the pins were adopted.

Day 26's guardrail alerting was live-verified against real Redis and
Postgres: a forced spend-cap breach (`assert_within_spend_cap` against a
real Redis counter set far over the cap) correctly logged at `CRITICAL`;
a real ACTIVE product's inventory sync task, run with a faked
zero-stock supplier snapshot, correctly logged at `WARNING` *and*
persisted a `guardrail_alerts` row with the right `name`/`context`
(confirmed via direct SQL query). A restock (the reverse transition)
was confirmed to emit no alert, matching intent -- "went out of stock"
is the alertable event, coming back in stock is not.

Day 30's dashboard was live-verified against the real app/DB in two
passes. First against the *actual* accumulated state of the dev
database (1,206 orders — all leftover artifacts from this session's own
stress tests, not real business data), which the dashboard correctly
summarized including a 100% RTO rate — an honest reflection of test
data, not a bug. That debris was then cleaned up, and a second pass
created a realistic mix (5 confirmed, 3 fulfilled, 2 RTO, 1 cancelled, 1
pending, 1 high-risk-hold) plus one real stockout-triggered guardrail
alert; the dashboard correctly reported a 0.2000 RTO rate (2 of the 10
shippable orders) and the persisted alert under "warning: 1" — while a
separately-triggered spend-cap breach correctly did *not* appear (that
call site has no DB session, by design, so it logs but doesn't
persist — a real, intentional gap the dashboard output makes visible
rather than hides). Also caught and fixed live: the script's own
sys.path handling didn't support its documented direct-invocation form
(`python scripts/business_dashboard.py` failed with `ModuleNotFoundError`
until a path-insertion shim was added) — found by literally running the
command as documented, not just importing it in a test.

Day 2's rate-limit middleware was live-verified against real Redis (no
mocked bucket): with `capacity=3, refill_per_second=1.0`, 12 back-to-back
calls through the real `ShopifyPublisher._post_graphql` (httpx transport
mocked, since no real store credentials exist) burst through the first
3 instantly, then correctly paced calls 4-12 roughly 1 second apart via
the exact same retry-with-backoff path a real Shopify 429 already uses
-- total elapsed ~9.7s for 12 calls, not the near-instant time an
unthrottled client would take. The full live app/Celery worker was also
restarted on the new code and confirmed healthy with all tasks still
registered.

Day 22's courier integration was live-verified end-to-end against the
real app/DB/Celery worker across three scenarios: a real Celery-enqueued
task against genuinely unconfigured Trax/PostEx credentials correctly
logged and persisted a CRITICAL `courier_waybill_failed` alert and left
the order without a waybill (the actual BLOCKED-ON-HUMAN state today,
not a crash); a faked courier client then successfully booked a waybill
for the same order, correctly persisting the waybill number, courier
name, quoted fee, and timestamp; and a third run against the
now-already-booked order confirmed the idempotency guard works --
the (still-faked) courier client was never even called, and the
original waybill number was left untouched.

P0.4's order PII retention procedure was live-verified against the real
app/DB/Celery worker with three real orders: an old (200-day) RTO order
correctly had its `customer_phone`/`address_line` scrubbed to
`[REDACTED]` while `subtotal`/`rto_penalty`/`status` survived untouched;
a recent cancelled order (same terminal status, just not old enough)
was correctly left alone; and an old (400-day) still-pending order was
also correctly left alone despite its age, since it isn't terminal yet.
The task was run through the actual live Celery worker (not just a
direct function call), confirming end-to-end wiring.

The DSR fulfillment CLI was live-verified against real data: created a
fulfilled order, a confirmed (still-active) order, and a WhatsApp
message, all for the same phone number. Export mode correctly returned
all three. Erase mode correctly erased the fulfilled order and the
WhatsApp message while explicitly refusing the confirmed order with a
clear reason and an "ACTION NEEDED" flag in the CLI output. The
confirmed order was then cancelled (simulating it later resolving) and
the exact same erase command re-run: the already-scrubbed order
correctly no longer matched the lookup (can't search by a phone number
that's been redacted from that row), and the newly-terminal cancelled
order was picked up and erased on this follow-up run, exactly as the
"re-run once it resolves" guidance in the tool's own output says to do.

Day 6's backup/restore procedure was rehearsed for real, not just
written: backed up the live dev database (64 products and other tables)
with `scripts/backup_database.sh`, restored that exact dump into a
scratch database with `scripts/restore_database.sh`, and confirmed both
row counts *and* row-level content (including custom Postgres enum
types and the `alembic_version` table) matched exactly between the
original and restored databases. Turned into a repeatable,
self-skipping pytest (`tests/test_backup_restore_scripts.py`) so this
stays a live, re-checkable guarantee rather than a one-time manual proof.

Day 8's review-sampling fix was live-verified against the real pipeline
(Claude client faked, same reasoning as Day 8/18's other live
verifications -- no real Anthropic key exists): a non-regulated
HOME-category product run through the real pipeline with the sample
rate forced to 100% was correctly held in Draft via the same
`mark_pending_review` path regulated categories use; the same product
shape with the rate forced to 0% correctly proceeded past the gate to a
real (and correctly failing, since no Shopify credentials exist)
publish attempt -- confirming the gate itself works without needing to
wait for a lucky random draw in an unmocked test.

**Known, pre-existing limitation, not introduced by this session's
work**: once a product is held via `mark_pending_review` (whether by
the regulated-category gate or the new sampling gate), there is still
no mechanism for a human to actually approve it and resume the
pipeline -- `Product.reviewed_at` exists as a field but nothing sets it.
This gap already existed for regulated categories before this session
and is now shared by sampled listings too. Deliberately not built as
part of this fix: the roadmap names "sampling," not an approval/resume
workflow, and building one now would be inventing a feature rather than
closing a named gap. Worth flagging as a real next slice.

## BLOCKED-ON-HUMAN

Nothing below can be simulated or faked. Each blocks specific later work.

| # | What's needed | Blocks | Where it plugs in |
|---|---|---|---|
| 1 | File US LLC or UK LTD (P0.1) | Stripe/PayPal business account approval, everything financial in Phase 5 | — |
| 2 | Open Wise Business + Pakistan business bank account, fund $500 float (P0.2) | Day 3 sourcing float, ad account funding | — |
| 3 | Tax registration: US nexus check, EU VAT/IOSS, FBR (P0.3) | Shopify Tax config, Day 5 checkout | Shopify admin → Taxes |
| 4 | Secrets vault account (Doppler/AWS Secrets Manager/1Password) (P0.5) | Where all tokens below actually live in staging/prod | `.env.example` lists every var name the vault needs to inject |
| 5 | Shopify store + Shopify Markets set up, private app created | Day 1, Day 2, Day 10 publish — `SHOPIFY_STORE_DOMAIN`, `SHOPIFY_ADMIN_API_TOKEN`, `SHOPIFY_WEBHOOK_SECRET` | `.env` |
| 6 | AutoDS account + store link | Day 3 sourcing (and: the product/order market-tagging convention in `app/webhooks/shopify_mapping.py` is a placeholder until AutoDS's real tagging is known). Day 11's inventory sync daemon is fully built and tested against a faked supplier client — this only blocks it polling the *real* AutoDS API; once the account exists, point `AUTODS_API_BASE_URL`/`AUTODS_API_KEY` at it and confirm `_parse_snapshot` in `app/integrations/supplier_client.py` matches AutoDS's real response shape (currently a documented placeholder) | `.env`: `AUTODS_API_BASE_URL`, `AUTODS_API_KEY` |
| 7 | Markaz + HHC distributor accounts, plus a secondary global supplier (Zendrop/CJ) for Day 11's backup-supplier failover | Day 4 local sourcing; Day 11's failover target | `.env`: `BACKUP_SUPPLIER_API_BASE_URL`, `BACKUP_SUPPLIER_API_KEY` |
| 8 | Stripe + PayPal business accounts (needs #1 first) | Day 5 checkout, Day 23 tracking sync | `.env`: `STRIPE_SECRET_KEY`, `PAYPAL_CLIENT_ID`/`SECRET` |
| 9 | Meta Business verification + WhatsApp Business API approval (P0.6) | Day 13/14 send-side is fully built and tested — this only blocks it going *live*. Also gates the Confirm/Cancel template itself needing Meta's template-approval process, separate from the API credential | `.env`: `WHATSAPP_*` |
| 10 | Creatomate or Bannerbear account | Day 17 video rendering | — |
| 11 | Meta + TikTok Business Manager / ad accounts (need ≥2 each per the diversification rule) | Day 19 | `.env`: `META_*`, `TIKTOK_*` |
| 12 | Trax / PostEx courier contracts | `DOMESTIC_DEFAULT_COURIER_FEE_PKR` is a placeholder average until this lands. Day 22's waybill-booking flow is fully built and tested against a faked courier client — this only blocks it booking a *real* waybill; once a contract exists, point `TRAX_API_BASE_URL`/`TRAX_API_KEY` (or the PostEx equivalents) at it and confirm `_parse_waybill_response` in `app/integrations/courier_client.py` matches the real response shape (currently a documented placeholder) | `.env`: `TRAX_API_KEY`, `TRAX_API_BASE_URL`, `POSTEX_API_KEY`, `POSTEX_API_BASE_URL` |
| 13 | QuickBooks/Xero account | Day 24 accounting sync | — |
| 14 | Sentry account + DSN (Day 6/26) | Error tracking is fully wired in both the FastAPI process and the Celery worker/beat process (see the Built table row above) but is a safe no-op without a real DSN -- until one exists, unhandled exceptions in production are only visible via the structured JSON logs, not paged/aggregated anywhere | `.env`: `SENTRY_DSN` |
| 15 | CJdropshipping API account | Module 1 discovery is fully built and tested against a faked provider client — this only blocks it polling the *real* CJdropshipping API; once the account exists, point `CJDROPSHIPPING_API_BASE_URL`/`CJDROPSHIPPING_API_KEY` at it and confirm `_parse_candidate` in `app/integrations/trend_providers.py` matches the real response shape (currently a documented placeholder, same situation as AutoDS/Trax/PostEx) | `.env`: `CJDROPSHIPPING_API_BASE_URL`, `CJDROPSHIPPING_API_KEY` |
| 16 | AliExpress affiliate/dropshipping API access | Same as #15, for `AliExpressClient` | `.env`: `ALIEXPRESS_API_BASE_URL`, `ALIEXPRESS_API_KEY` |
| 17 | A licensed bestseller/market-data provider (e.g. Jungle Scout, Helium10) | `AmazonBestSellersProvider` deliberately raises rather than scrapes -- Amazon's ToS explicitly prohibits scraping Best Sellers pages, and there's no legitimate public API for this data. A procurement decision, not a code problem | `app/integrations/trend_providers.py::AmazonBestSellersProvider` |
| 18 | None realistically exists yet | `TikTokTrendProvider` (TikTok's public API is ads-only, no organic trend-discovery endpoint) and `PinterestTrendsProvider` (Pinterest Trends has no public API at all) are both documented `NotImplementedError` stubs with no known legitimate path today, unlike #15-17 above which just need an account | `app/integrations/trend_providers.py` |

## What I need from you to unblock the next chunk of buildable work

Everything above is genuinely yours to go do — I can't create accounts or
sign legal documents. But you don't need all 18 before I can keep
building. The highest-leverage next actions, in order:

1. **Start #9 (Meta/WhatsApp verification) and #1 (entity filing) today** — both have 1-3 week lead times and gate the most downstream work. The WhatsApp send-side is fully built and waiting on this specifically — also submit the `order_confirmation_cod` template for Meta's approval once verification completes, template approval has its own lead time.
2. **Get a Shopify Partner/dev store** (#5) — this is now the single highest-leverage unlock: the full Day 7→10 pipeline (webhook → AI enrichment → pricing → publish) is built and tested against mocks, but has never run against a real store. A free Shopify dev store is enough; doesn't need to be the live store.
3. **Anthropic API key** — not in the blocked list above since it's a personal account, not a business one; get this whenever, it unblocks running Day 8 enrichment for real instead of against the test mocks.

Once you have any of these, drop the values into `.env` (never commit it)
and say so — I'll run the pipeline end-to-end against real infra and fix
whatever the mocks didn't catch.

## Next buildable step (no external input needed)

A note on this section's own track record: earlier revisions declared
"every credential-free item is now built" and were wrong *nineteen*
times since -- P0.4's order-PII retention/DSR fulfillment, Day 6's
backup/restore procedure, Day 8's review-sampling gate, Day 13's
WhatsApp session-window gate, Day 6/26's structured-logging + Sentry
gates, Day 14's missing HITL human-review queue, Day 26/30's missing
guardrail-alert detail view, Day 7's lost-enrichment-enqueue gap, Day
6/27's model/migration schema drift, P0.5's `.env.example` drift, Day
13's missing WhatsApp webhook idempotency, Day 18's missing ad-copy
regulated-category review gate, Day 24's missing RTO penalty ceiling,
Day 22's missing courier-fee ceiling, Day 11's missing supplier-cost-
change ceiling, and -- found not in the original codebase but in this
session's *own* fixes, by an explicit deeper self-review request --
Day 7's requeue-sweep having no duplicate-processing guard, Day 11/22's
two live ceilings not actually being configurable despite looking like
they were, Day 18's *own* review-queue fix missing the separate
`NEEDS_REVIEW` (keyword-filter-exhausted) case entirely, and Day 13's
*own* idempotency fix sharing one batch commit across messages while
enqueuing per-message inside the loop (see the Built table rows above
for all of these) were all found *after* that claim was made. Seven
different audit methods have each independently turned up real gaps,
and are now the standing toolkit for this section rather than a
one-time pass:
  1. Grep for a model/service's own docstring admitting something isn't
     built yet ("not yet built", "not wired", "no caller") rather than
     trusting a summary table that it is -- found the HITL queue gap.
  2. Check what else lives only in the FastAPI process (app/main.py)
     that the Celery worker -- where nearly all real logic runs --
     never gets, once one such gap turns up -- found the Sentry gap
     immediately after the logging gap.
  3. A systematic sweep for every function in services/repositories with
     zero call sites in production code outside its own defining file
     (only ever referenced by its own tests) -- found the alert-detail
     view, the enrichment-enqueue recovery gap, one dead function
     (`whatsapp_repo.count_messages`, removed), and one designed-but-
     bypassed abstraction (`decide_outbound_reply_kind`, now actually
     used). Most hits from that sweep were legitimate (called from
     within the same file, or correctly unwired pending a
     BLOCKED-ON-HUMAN item like the Day 19-21 ad guardrails) -- each
     needs individual triage, not a blind "wire everything up".
  4. Run `alembic check` (compares live DB + migrations against actual
     model metadata) instead of assuming "migrations exist" means
     "migrations match the models" -- found the NOT NULL and index
     drift dating back to migration 0001, invisible to every test that
     only exercises ORM-mediated inserts (which always populate the
     columns correctly regardless of what the DB schema itself enforces).
  5. Diff `Settings`' actual fields against `.env.example` instead of
     trusting that a documentation file kept pace with `config.py` --
     found 18 missing settings, now guarded against recurrence by
     `tests/test_env_example_completeness.py`.
  6. Re-check every relevant subsystem against CLAUDE.md's own
     production-bar bullet points line by line, rather than assuming a
     bar met by the first thing built to it was met by everything else
     that should meet it too -- found the WhatsApp webhook (Day 13/14)
     had signature verification but zero idempotency handling (the
     first webhook, Shopify's, got Day 7's idempotency treatment; the
     second one never did); found Day 18's ad copy pipeline gated only
     on the automated keyword filter with no human-review linkage at
     all, despite the exact same "no direct LLM-to-storefront path in
     regulated categories" bar Day 8 already correctly enforces for
     product listings; and found that none of the RTO penalty (Day 24),
     the courier-quoted fee (Day 22), or the supplier-reported cost
     driving Day 11's fully-automated live price push had any ceiling
     at all, despite pricing (the other financial formula the same
     bullet names) already having one -- the last of these three being
     the only one actually live today, making it the most consequential
     finding of the entire session.
  7. Turn the same scrutiny on this session's *own* prior fixes, not
     just the original codebase -- explicitly requested, and the most
     productive single pass yet, catching four distinct real issues in a
     row. Re-reading the requeue-sweep fix found it had introduced a
     genuine duplicate-processing bug (no guard against reprocessing a
     product no longer `PENDING_ENRICHMENT`, safe only because nothing
     had ever needed a second `.delay()` for the same product_id before
     that fix existed). Re-reading the two live financial-ceiling fixes
     found they silently skipped this codebase's own established "live
     thresholds come from Settings" convention -- and the fix included
     tests using a value deliberately different from the guardrail's
     hardcoded default, since the original tests' fake-settings values
     happened to equal it and couldn't have caught the bug being fixed.
     Continuing the same pass on the ad-copy review-gate fix itself (not
     just adjacent code) found it had only ever covered *one* of the two
     reasons `AdCopyComplianceStatus` documents an ad copy draft needing
     a human -- the regulated-category gate, missing the separate
     `NEEDS_REVIEW` case entirely, even though that fix's whole premise
     was "give this kind of thing visibility". Continuing further onto
     the WhatsApp idempotency fix itself found its batch design was the
     bug: one shared commit across a whole message batch, with each
     message's real Celery enqueue happening *inside* the loop before
     that commit -- comparing it side-by-side against how the Shopify
     webhooks actually avoid this (commit *before* enqueue, one resource
     per delivery) is what surfaced it. A fix earning its own line in
     this table is not the same as a fix being correct, or even complete
     -- re-auditing new work with the same skepticism as old work,
     including re-checking a fix's own stated scope against what it
     actually covers and comparing its design against this codebase's
     own proven patterns for the same problem, is now part of the
     standing toolkit too, not a one-time request.
Still: treat "nothing is left" as a claim to re-verify next time too,
not a conclusion to trust by default.

**What that pass found still open, and why each is correctly left
alone:**
- Day 19-21's ad-network items (Campaign/AdSet model, spend/ROAS
  auto-pause, chargeback monitor) need either a real Meta/TikTok
  account or real Stripe/PayPal data that don't exist -- their pure
  guardrail logic is already built and tested
  (`app/services/guardrails.py`), only the data source is missing.
  Inventing a Campaign/AdSet schema speculatively risks building it
  structurally wrong before real API access reveals the actual shape.
- Day 17 (Creatomate/Bannerbear), Day 23 (needs both a real courier
  tracking number and a real Stripe/PayPal transaction object, and Day
  5 doesn't exist either) -- genuinely blocked.
- Day 24's QuickBooks/Xero sync -- needs a real accounting-software
  account (#13).
- A handful of items are process/business tasks, not code: Day 4's
  "identify a second local distributor" (a sourcing decision), Day 5's
  "explicit per-market refund/return policy" (legal content, needs a
  real storefront to publish on regardless), Day 10's "calendar a
  quarterly [API] deprecation review" and the FX-exposure/API-cadence
  Operational Rules (recurring human review cadences, not a system
  behavior to implement). None of these are gaps in the software.
- Day 6's "staging environment mirroring prod" -- the *pattern*
  (env-driven `Settings`, `ENVIRONMENT=development/staging/production`)
  already supports it; what's missing is an actually-deployed second
  environment, which needs real hosting, not more code.

If another credential-free gap surfaces, it's more likely to be found
by this same line-by-line method than by re-scanning this table.

The highest-leverage external action remains a real Shopify store (#5)
-- Day 7-11/18/22's entire pipeline has only ever run against
mocks/faked transports, never a real store. See "What I need from you"
above for the full priority order (#9 Meta/WhatsApp verification and #1
entity filing both still have the longest lead times).

Day 17/19/20/23 remain genuinely blocked in sequence (Creatomate/
Bannerbear #10, Meta/TikTok ad accounts #11, Day 20's circuit breaker
needs Day 19's real ad sets to pause, and Day 23's tracking sync needs
the Stripe/PayPal accounts from #8). Day 2, Day 6, Day 8, Day 11, Day
21, Day 22, and Day 25/26/28/29/30 (this session) close out every
currently-identified non-blocked gap in Phases 1, 2, 4, 5, and 6 --
"currently-identified" doing real work in that sentence.

## Module 1 — autonomous product discovery (new, beyond the original CLAUDE.md roadmap)

A separate, much larger request landed mid-session: a 10-module spec to
make the whole backend autonomous (discovery, enrichment, pricing,
creative, publishing, order/customer automation, background services, a
dashboard). Given the size -- comparable to several more "Day N" slices,
each of which takes a full build→test→live-verify→document cycle at this
project's bar -- this was scoped down to **Phase 1 only** (Module 1:
discovery) via a written, user-approved plan
(`~/.claude/plans/pure-discovering-turing.md`), rather than attempted in
one pass. See the Built table row above for what shipped.

Two decisions worth remembering next session:
- **Review gates were explicitly kept, not relaxed.** Discovered
  products go through the exact same Day 8 human-review gates (regulated
  categories, sampled review) as webhook-sourced ones -- "zero human
  intervention" from the original request does not mean bypassing
  CLAUDE.md's production bar.
- **The dashboard stays a CLI**, extending `scripts/business_dashboard.py`
  rather than standing up a new authenticated HTTP surface, consistent
  with Day 29's zero-admin-HTTP-surface finding.

**Not built yet (the plan's own follow-up list, not fabricated as done):**
- Module 4 (AI image/video): overlaps substantially with the
  already-blocked Day 17 (Creatomate/Bannerbear, #10); background removal
  (e.g. remove.bg) is a separately buildable new piece.
- Module 6 extension: placing a real supplier order via CJdropshipping
  once an order is confirmed -- needs #15's real account plus a new
  order-placement task.
- Module 7 extension: an AI-powered FAQ/conversation responder layered
  onto the existing WhatsApp state machine.
- Module 8: mostly already exists (Day 11 inventory sync, Day 23
  tracking); scheduling discovery itself is the only new piece, and
  Phase 1 already covers it.
