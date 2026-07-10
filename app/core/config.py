"""
Central settings object. Every credential in this app is read from the
process environment — nothing is ever hardcoded or imported from a
committed file. In local dev, `.env` fills the environment (via
python-dotenv, loaded below only when ENVIRONMENT=development). In
staging/prod, the secrets vault (Doppler / AWS Secrets Manager /
1Password) injects these same variable names into the process
environment before startup — this file doesn't change between the two;
only where the values come from changes.

P0.5 / Day 2: SHOPIFY_ADMIN_API_TOKEN and every other credential below
must come from the vault in any non-development environment. Do not add
a default value to any secret field — a missing credential should fail
loudly at startup, not silently fall back to an empty string in prod.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: str = Field(default="development", alias="ENVIRONMENT")

    # --- Data layer ---
    database_url: str = Field(alias="DATABASE_URL")
    redis_url: str = Field(alias="REDIS_URL")

    # --- Shopify ---
    shopify_store_domain: Optional[str] = Field(default=None, alias="SHOPIFY_STORE_DOMAIN")
    shopify_admin_api_token: Optional[str] = Field(default=None, alias="SHOPIFY_ADMIN_API_TOKEN")
    shopify_admin_api_version: str = Field(default="2025-01", alias="SHOPIFY_ADMIN_API_VERSION")
    shopify_webhook_secret: Optional[str] = Field(default=None, alias="SHOPIFY_WEBHOOK_SECRET")
    # Day 2 [CRITICAL]: rate-limit middleware for this app's own outbound
    # calls to the Admin API -- distinct from Shopify's own 429 responses
    # (already handled reactively via retry_with_backoff). Shopify's real
    # GraphQL Admin API limit is cost-point-based (bucket size and refill
    # rate vary by plan and API version), not a flat requests/sec number
    # -- modeling that exactly isn't verifiable without a real store
    # (#5 BLOCKED-ON-HUMAN), so this is a deliberately conservative
    # per-request throttle (well under Shopify's documented minimum
    # refill rate) meant to reduce how often we ever hit a real 429 in
    # the first place, not to be a precise cost simulator. Revisit once
    # a real store's actual rate-limit responses can be observed.
    shopify_admin_token_bucket_capacity: int = Field(default=40, alias="SHOPIFY_ADMIN_TOKEN_BUCKET_CAPACITY")
    shopify_admin_token_bucket_refill_per_second: float = Field(
        default=2.0, alias="SHOPIFY_ADMIN_TOKEN_BUCKET_REFILL_PER_SECOND"
    )

    # --- Anthropic ---
    anthropic_api_key: Optional[str] = Field(default=None, alias="ANTHROPIC_API_KEY")
    claude_model: str = Field(default="claude-sonnet-5", alias="CLAUDE_MODEL")
    claude_daily_spend_cap_usd: float = Field(default=25.00, alias="CLAUDE_DAILY_SPEND_CAP_USD")
    # Per-million-token pricing used only to estimate spend against the cap
    # above -- deliberately the stable (non-introductory) claude-sonnet-5
    # rate, not the $2/$10 intro rate active through 2026-08-31, so the cap
    # doesn't under-count spend once intro pricing expires. Revisit whenever
    # Anthropic publishes a price change, same cadence as the FX-exposure
    # operational rule in CLAUDE.md.
    claude_input_price_per_mtok_usd: float = Field(default=3.00, alias="CLAUDE_INPUT_PRICE_PER_MTOK_USD")
    claude_output_price_per_mtok_usd: float = Field(default=15.00, alias="CLAUDE_OUTPUT_PRICE_PER_MTOK_USD")

    # --- WhatsApp Cloud API (Day 13/14) ---
    whatsapp_phone_number_id: Optional[str] = Field(default=None, alias="WHATSAPP_PHONE_NUMBER_ID")
    whatsapp_access_token: Optional[str] = Field(default=None, alias="WHATSAPP_ACCESS_TOKEN")
    whatsapp_app_secret: Optional[str] = Field(default=None, alias="WHATSAPP_APP_SECRET")
    whatsapp_verify_token: Optional[str] = Field(default=None, alias="WHATSAPP_VERIFY_TOKEN")
    # Pinned the same way as Shopify's Admin API version -- Meta also
    # deprecates Graph API versions on a schedule; a bare default would
    # silently ride whatever version Meta considers current.
    whatsapp_api_version: str = Field(default="v21.0", alias="WHATSAPP_API_VERSION")
    whatsapp_confirm_template_name: str = Field(
        default="order_confirmation_cod", alias="WHATSAPP_CONFIRM_TEMPLATE_NAME"
    )
    # Day 14 [HIGH]: sub-threshold-confidence replies route to a human
    # rather than being auto-acted on. Configurable so ops can tighten it
    # without a deploy if the keyword classifier proves too permissive.
    whatsapp_hitl_confidence_threshold: float = Field(default=0.85, alias="WHATSAPP_HITL_CONFIDENCE_THRESHOLD")
    # Day 14 [HIGH] / P0.4: chat transcripts get a real deletion timer,
    # not just a published retention policy.
    whatsapp_transcript_retention_days: int = Field(default=30, alias="WHATSAPP_TRANSCRIPT_RETENTION_DAYS")
    # P0.4 [CRITICAL]: same requirement, applied to checkout PII
    # (customer_phone/address_line) on Order rows -- see
    # app/tasks/order_retention_tasks.py. 180 days (~6 months) past an
    # order reaching a terminal status (fulfilled/cancelled/RTO) is a
    # defensible default balancing dispute/chargeback investigation
    # windows (which can run several months) against not holding PII
    # indefinitely -- revisit against real legal/compliance guidance
    # once P0.3's tax/nexus review and a real DPA are in place.
    order_pii_retention_days: int = Field(default=180, alias="ORDER_PII_RETENTION_DAYS")

    # --- Payments ---
    stripe_secret_key: Optional[str] = Field(default=None, alias="STRIPE_SECRET_KEY")
    stripe_webhook_secret: Optional[str] = Field(default=None, alias="STRIPE_WEBHOOK_SECRET")
    paypal_client_id: Optional[str] = Field(default=None, alias="PAYPAL_CLIENT_ID")
    paypal_client_secret: Optional[str] = Field(default=None, alias="PAYPAL_CLIENT_SECRET")

    # --- Ad platforms ---
    meta_app_id: Optional[str] = Field(default=None, alias="META_APP_ID")
    meta_app_secret: Optional[str] = Field(default=None, alias="META_APP_SECRET")
    meta_ad_account_id_primary: Optional[str] = Field(default=None, alias="META_AD_ACCOUNT_ID_PRIMARY")
    meta_ad_account_id_backup: Optional[str] = Field(default=None, alias="META_AD_ACCOUNT_ID_BACKUP")
    tiktok_app_id: Optional[str] = Field(default=None, alias="TIKTOK_APP_ID")
    tiktok_app_secret: Optional[str] = Field(default=None, alias="TIKTOK_APP_SECRET")

    # --- Ad guardrails (Day 21) ---
    daily_ad_spend_cap_usd: float = Field(default=100.00, alias="DAILY_AD_SPEND_CAP_USD")
    min_roas_floor: float = Field(default=2.0, alias="MIN_ROAS_FLOOR")

    # --- Operational rules (Day 30 dashboard) ---
    # CLAUDE.md's Operational Rules: "$500 USD minimum float buffer" for
    # global ad account settlement. The *actual* float isn't tracked
    # anywhere yet -- no real bank account exists (BLOCKED-ON-HUMAN #2) --
    # so the dashboard can only report this required minimum, not a real
    # comparison, until that account exists.
    global_ad_account_min_float_usd: float = Field(default=500.00, alias="GLOBAL_AD_ACCOUNT_MIN_FLOAT_USD")

    # --- Ad copy compliance (Day 18) ---
    # Bounded the same way as enrichment_max_attempts -- a rewrite that
    # still violates after N tries needs a human, not an infinite loop.
    ad_copy_max_rewrite_attempts: int = Field(default=3, alias="AD_COPY_MAX_REWRITE_ATTEMPTS")

    # --- Domestic pricing formula constants (Day 9) ---
    domestic_cost_multiplier: float = Field(default=2.2, alias="DOMESTIC_COST_MULTIPLIER")
    domestic_rto_buffer_pkr: float = Field(default=250, alias="DOMESTIC_RTO_BUFFER_PKR")
    domestic_rounding_increment_pkr: int = Field(default=50, alias="DOMESTIC_ROUNDING_INCREMENT_PKR")
    # Placeholder average courier fee used at listing-time pricing, until
    # Day 22's Trax/PostEx integration can quote a real per-order fee by
    # weight/zone. Deliberately a named, env-overridable constant rather
    # than a bare 0 so the placeholder is visible and searchable.
    domestic_default_courier_fee_pkr: float = Field(default=200.00, alias="DOMESTIC_DEFAULT_COURIER_FEE_PKR")

    # --- Enrichment pipeline (Day 8) ---
    enrichment_max_attempts: int = Field(default=5, alias="ENRICHMENT_MAX_ATTEMPTS")
    # Day 8 [HIGH]: distinct from requires_full_review's 100% review for
    # regulated categories -- this samples a fraction of *every other*
    # AI-enriched listing into the same human review queue before it
    # goes live, to catch enrichment quality drift a customer complaint
    # would otherwise be the first signal of. 10% is a starting point,
    # not a measured optimum -- tune once real review-queue throughput
    # and catch-rate data exist.
    enrichment_review_sample_rate: float = Field(default=0.10, alias="ENRICHMENT_REVIEW_SAMPLE_RATE")

    # Day 7 [CRITICAL]-adjacent: recovers a product whose enrichment task
    # enqueue was lost (a broker hiccup between the webhook's DB commit and
    # its process_product_created.delay() call, or the process crashing in
    # between) -- `enrichment_attempts == 0` unambiguously means the task
    # was never even attempted once, as distinct from a product legitimately
    # mid-retry (e.g. waiting out a Claude spend-cap reset, which can take
    # up to ~24h) -- see product_repo.list_never_attempted_pending_enrichment.
    # The grace period must stay well short of the sweep interval finding a
    # product that's simply new; 30 minutes comfortably exceeds normal
    # webhook-to-worker-pickup latency without racing a legitimate in-flight
    # first attempt.
    enrichment_requeue_stale_after_minutes: int = Field(default=30, alias="ENRICHMENT_REQUEUE_STALE_AFTER_MINUTES")
    enrichment_requeue_sweep_interval_minutes: int = Field(
        default=15, alias="ENRICHMENT_REQUEUE_SWEEP_INTERVAL_MINUTES"
    )

    # --- International pricing formula constants (Day 3) ---
    intl_cost_multiplier: float = Field(default=3.0, alias="INTL_COST_MULTIPLIER")
    intl_flat_fee_usd: float = Field(default=4.99, alias="INTL_FLAT_FEE_USD")

    # --- Couriers (Day 22) ---
    # Base URL/endpoint shape are placeholders pending real Trax/PostEx
    # API docs once courier contracts (#12 BLOCKED-ON-HUMAN) land -- see
    # app/integrations/courier_client.py's module docstring, same
    # convention as the Day 11 supplier client. Trax is tried first if
    # both are configured; PostEx is the fallback, not an automatic
    # failover pair like Day 11's primary/backup supplier -- the
    # roadmap's Day 22 doesn't ask for that, just "Trax/PostEx" as
    # either acceptable option.
    trax_api_key: Optional[str] = Field(default=None, alias="TRAX_API_KEY")
    trax_api_base_url: Optional[str] = Field(default=None, alias="TRAX_API_BASE_URL")
    postex_api_key: Optional[str] = Field(default=None, alias="POSTEX_API_KEY")
    postex_api_base_url: Optional[str] = Field(default=None, alias="POSTEX_API_BASE_URL")
    # CLAUDE.md production bar: "every ... financial formula has an
    # explicit, testable ceiling." A courier-quoted fee outside this
    # range is clipped rather than applied as-is, since a parsing bug or
    # corrupted response should never silently corrupt the profitability
    # model. See app.services.guardrails.is_courier_fee_plausible.
    courier_fee_max_plausible_pkr: float = Field(default=1000.00, alias="COURIER_FEE_MAX_PLAUSIBLE_PKR")

    # --- Inventory & price sync daemon (Day 11) ---
    # Primary supplier (AutoDS, Day 3). Base URL/endpoint shape are
    # placeholders pending real AutoDS API docs once account access (#6
    # in STATUS.md's BLOCKED-ON-HUMAN table) lands -- see
    # app/integrations/supplier_client.py's module docstring.
    autods_api_base_url: Optional[str] = Field(default=None, alias="AUTODS_API_BASE_URL")
    autods_api_key: Optional[str] = Field(default=None, alias="AUTODS_API_KEY")
    # Backup supplier (Day 3 [HIGH] secondary global supplier, e.g.
    # Zendrop/CJ, per CLAUDE.md) -- configured but inactive until the
    # daemon's failover logic switches a product's supplier_source to
    # BACKUP after too many consecutive primary-source failures.
    backup_supplier_api_base_url: Optional[str] = Field(default=None, alias="BACKUP_SUPPLIER_API_BASE_URL")
    backup_supplier_api_key: Optional[str] = Field(default=None, alias="BACKUP_SUPPLIER_API_KEY")

    inventory_sync_poll_interval_hours: int = Field(default=6, alias="INVENTORY_SYNC_POLL_INTERVAL_HOURS")
    # After this many consecutive sync failures against the primary
    # supplier for a given product, fail over to the backup supplier
    # rather than continuing to retry a source that's persistently down.
    inventory_sync_max_consecutive_failures: int = Field(
        default=3, alias="INVENTORY_SYNC_MAX_CONSECUTIVE_FAILURES"
    )
    # Redis token-bucket throttle so the daemon never hammers the
    # supplier API faster than it can handle -- capacity is the burst
    # size, refill_per_second the steady-state rate.
    inventory_sync_token_bucket_capacity: int = Field(
        default=5, alias="INVENTORY_SYNC_TOKEN_BUCKET_CAPACITY"
    )
    inventory_sync_token_bucket_refill_per_second: float = Field(
        default=1.0, alias="INVENTORY_SYNC_TOKEN_BUCKET_REFILL_PER_SECOND"
    )
    # CLAUDE.md production bar: "every ... financial formula has an
    # explicit, testable ceiling." Day 11's price push is fully automated
    # with no human review -- an implausible supplier-reported cost jump
    # (more than this multiple in either direction) skips the sync cycle
    # entirely rather than pushing a potentially corrupted price to the
    # live storefront. See app.services.guardrails.is_supplier_cost_change_plausible.
    supplier_cost_change_max_multiple: float = Field(default=5.0, alias="SUPPLIER_COST_CHANGE_MAX_MULTIPLE")

    # --- Module 1: autonomous product discovery ---
    # CJdropshipping/AliExpress/AutoDS-adjacent placeholders -- same "no
    # verified account yet" situation as every other supplier client in
    # this codebase (see app/integrations/trend_providers.py).
    cjdropshipping_api_base_url: Optional[str] = Field(default=None, alias="CJDROPSHIPPING_API_BASE_URL")
    cjdropshipping_api_key: Optional[str] = Field(default=None, alias="CJDROPSHIPPING_API_KEY")
    aliexpress_api_base_url: Optional[str] = Field(default=None, alias="ALIEXPRESS_API_BASE_URL")
    aliexpress_api_key: Optional[str] = Field(default=None, alias="ALIEXPRESS_API_KEY")
    # A discovered candidate below this score is never turned into a
    # Product row -- see app.services.product_discovery.score_candidate.
    product_discovery_min_score: float = Field(default=60.0, alias="PRODUCT_DISCOVERY_MIN_SCORE")
    product_discovery_poll_interval_hours: int = Field(default=12, alias="PRODUCT_DISCOVERY_POLL_INTERVAL_HOURS")
    # First-pass automated rejection thresholds -- see
    # app.services.product_discovery.is_rejected.
    product_discovery_min_supplier_rating: float = Field(
        default=3.0, alias="PRODUCT_DISCOVERY_MIN_SUPPLIER_RATING"
    )
    product_discovery_max_shipping_days: int = Field(default=45, alias="PRODUCT_DISCOVERY_MAX_SHIPPING_DAYS")
    # Google Trends needs no API credentials to construct (unlike every
    # other provider), so it would otherwise run automatically the
    # moment this task is scheduled -- an explicit opt-in, defaulting
    # off, so a real outbound call to Google never fires just because
    # the code exists, matching this app's "every external call is
    # deliberately configured" convention.
    product_discovery_enable_google_trends: bool = Field(default=False, alias="PRODUCT_DISCOVERY_ENABLE_GOOGLE_TRENDS")

    # --- Celery / Day 25 failover drill ---
    # Redis-as-broker has no way to detect a consumer (worker) dying
    # mid-task the way a real AMQP broker does -- it only redelivers an
    # unacked message once `visibility_timeout` elapses. Celery/kombu's
    # default is 3600s (1 hour), which is far longer than this app's own
    # `task_time_limit` (300s) -- a worker crashing mid-task would leave
    # that task un-retried for up to an hour. Set comfortably above
    # task_time_limit so a still-legitimately-running task is never
    # prematurely redelivered, but a genuinely orphaned one doesn't sit
    # for an hour either.
    celery_visibility_timeout_seconds: int = Field(default=600, alias="CELERY_VISIBILITY_TIMEOUT_SECONDS")

    # --- Observability ---
    sentry_dsn: Optional[str] = Field(default=None, alias="SENTRY_DSN")

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
