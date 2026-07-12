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

    # --- AI provider (Day 8, migrated Anthropic Claude -> Google Gemini) ---
    # Google AI Studio's free-tier API. `AIProvider`
    # (app/integrations/ai/base.py) is the only thing that reads
    # `gemini_api_key`/`gemini_model` directly -- every business-logic
    # caller (enrichment/ad-copy/conversation/discovery) goes through that
    # abstraction, never this field, so a future provider swap touches
    # this section only.
    gemini_api_key: Optional[str] = Field(default=None, alias="GEMINI_API_KEY")
    gemini_model: str = Field(default="gemini-3.5-flash", alias="GEMINI_MODEL")
    # Provider-agnostic daily spend cap + per-million-token pricing used to
    # estimate spend against it (app/ai/spend_tracker.py) -- one shared
    # limiter regardless of which AIProvider is configured. Google AI
    # Studio's free tier is quota- (requests/minute, requests/day), not
    # dollar-limited, so this cap is a safety ceiling for if/when a paid
    # Gemini tier is used, not an active constraint on the free tier
    # itself. Defaults to Gemini Flash's published per-token rate;
    # revisit whenever Google publishes a price change, same cadence as
    # the FX-exposure operational rule in CLAUDE.md.
    ai_daily_spend_cap_usd: float = Field(default=25.00, alias="AI_DAILY_SPEND_CAP_USD")
    ai_input_price_per_mtok_usd: float = Field(default=0.30, alias="AI_INPUT_PRICE_PER_MTOK_USD")
    ai_output_price_per_mtok_usd: float = Field(default=2.50, alias="AI_OUTPUT_PRICE_PER_MTOK_USD")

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
    # Module 7 extension (AI conversation responder): explicit opt-in,
    # default off. Distinct from GEMINI_API_KEY already being
    # configured for enrichment/ad-copy: those are internal content
    # generation, this is the AI provider replying directly to a real
    # customer in a live conversation -- a bigger behavioral commitment
    # that shouldn't turn on just because a key happens to be set for
    # something else.
    whatsapp_ai_conversation_enabled: bool = Field(default=False, alias="WHATSAPP_AI_CONVERSATION_ENABLED")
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
    # mid-retry (e.g. waiting out an AI spend-cap reset, which can take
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
    # Temu -- same "no verified account yet" placeholder situation, and
    # the least publicly certain API shape of any provider here (see
    # TemuClient's own docstring in app.integrations.trend_providers).
    temu_api_base_url: Optional[str] = Field(default=None, alias="TEMU_API_BASE_URL")
    temu_api_key: Optional[str] = Field(default=None, alias="TEMU_API_KEY")
    # Etsy Open API v3 -- real, public API shape (auth header is
    # `x-api-key`, not `Authorization: Bearer`), unverified field names
    # pending a live keystring. `etsy_api_key` is Etsy's "keystring".
    etsy_api_base_url: Optional[str] = Field(default=None, alias="ETSY_API_BASE_URL")
    etsy_api_key: Optional[str] = Field(default=None, alias="ETSY_API_KEY")
    # Amazon Product Advertising API 5.0 -- real AWS SigV4-signed request,
    # needs an Amazon Associates account (access/secret key pair) plus a
    # partner/associate tag, not a single bearer token.
    amazon_paapi_access_key: Optional[str] = Field(default=None, alias="AMAZON_PAAPI_ACCESS_KEY")
    amazon_paapi_secret_key: Optional[str] = Field(default=None, alias="AMAZON_PAAPI_SECRET_KEY")
    amazon_paapi_partner_tag: Optional[str] = Field(default=None, alias="AMAZON_PAAPI_PARTNER_TAG")
    amazon_paapi_region: str = Field(default="us-east-1", alias="AMAZON_PAAPI_REGION")
    amazon_paapi_host: str = Field(default="webservices.amazon.com", alias="AMAZON_PAAPI_HOST")
    # Alibaba.com (ICBU) + 1688.com -- real Alibaba Group "TOP" protocol
    # signing (see _TopProtocolClient), each needs its own app_key/secret
    # from its own open-platform business verification even though the
    # wire protocol is identical between the two properties.
    alibaba_api_base_url: Optional[str] = Field(default=None, alias="ALIBABA_API_BASE_URL")
    alibaba_app_key: Optional[str] = Field(default=None, alias="ALIBABA_APP_KEY")
    alibaba_app_secret: Optional[str] = Field(default=None, alias="ALIBABA_APP_SECRET")
    a1688_api_base_url: Optional[str] = Field(default=None, alias="A1688_API_BASE_URL")
    a1688_app_key: Optional[str] = Field(default=None, alias="A1688_APP_KEY")
    a1688_app_secret: Optional[str] = Field(default=None, alias="A1688_APP_SECRET")
    # TikTok Shop Partner/Open API -- real HMAC-SHA256-signed request,
    # needs a connected shop's access_token in addition to the
    # app_key/app_secret pair (distinct from TIKTOK_APP_ID/SECRET above,
    # which are for the Marketing/ads API, a different product).
    tiktok_shop_api_base_url: Optional[str] = Field(default=None, alias="TIKTOK_SHOP_API_BASE_URL")
    tiktok_shop_app_key: Optional[str] = Field(default=None, alias="TIKTOK_SHOP_APP_KEY")
    tiktok_shop_app_secret: Optional[str] = Field(default=None, alias="TIKTOK_SHOP_APP_SECRET")
    tiktok_shop_access_token: Optional[str] = Field(default=None, alias="TIKTOK_SHOP_ACCESS_TOKEN")
    # A discovered candidate below this score is never turned into a
    # Product row -- see app.services.product_discovery.score_candidate.
    product_discovery_min_score: float = Field(default=60.0, alias="PRODUCT_DISCOVERY_MIN_SCORE")
    # User's explicit workflow ask: scan every 30-60 minutes, not a
    # once-or-twice-a-day sweep -- 45 is the midpoint of that range.
    product_discovery_poll_interval_minutes: int = Field(default=45, alias="PRODUCT_DISCOVERY_POLL_INTERVAL_MINUTES")
    # "These N products are worth selling" -- a single discovery run
    # scores/accepts candidates from every provider, then keeps only the
    # top-scoring N (default 20, matching the user's own workflow
    # example) rather than creating a Product row for every single
    # candidate that merely clears product_discovery_min_score. See
    # app.services.product_discovery.rank_and_cap.
    product_discovery_max_new_products_per_run: int = Field(
        default=20, alias="PRODUCT_DISCOVERY_MAX_NEW_PRODUCTS_PER_RUN"
    )
    # Real AI-generated professional product photos for discovery-sourced
    # products, at zero cost -- see app/integrations/image_generation.py's
    # module docstring for why this is Pollinations.ai, not one of the
    # existing Gemini account's image models (all require a paid tier,
    # confirmed live). Defaults ON since it's free and no-key-required,
    # same "search/generate automatically out of the box" convention as
    # Google Trends and web-search discovery above.
    product_image_generation_enabled: bool = Field(default=True, alias="PRODUCT_IMAGE_GENERATION_ENABLED")
    # Default 3, not 1 -- user's explicit ask for multiple, more
    # professional/catalog-style photos per product ("make it beautiful
    # ... nike outfitters"). Originally defaulted to 1 after finding live
    # that Shopify fetching 3 URLs at once against Pollinations' 1-req/15s
    # anonymous tier produced 1 real photo + 2 `status: FAILED` media
    # entries -- `PollinationsImageProvider` now pre-fetches (and thus
    # generates + Cloudflare-caches) each image itself, sequentially,
    # before ever handing the URLs to Shopify, so Shopify's own fetch
    # always hits an already-real, already-cached response regardless of
    # count. The real cost of a higher count is latency, not reliability:
    # each additional image adds ~15s (Pollinations' own real anonymous
    # generation spacing) to this step.
    product_image_generation_count: int = Field(default=3, alias="PRODUCT_IMAGE_GENERATION_COUNT")
    # First-pass automated rejection thresholds -- see
    # app.services.product_discovery.is_rejected.
    product_discovery_min_supplier_rating: float = Field(
        default=3.0, alias="PRODUCT_DISCOVERY_MIN_SUPPLIER_RATING"
    )
    product_discovery_max_shipping_days: int = Field(default=45, alias="PRODUCT_DISCOVERY_MAX_SHIPPING_DAYS")
    # Google Trends needs no API credentials to construct (unlike every
    # other provider) and is a free public-data endpoint -- defaults to
    # ON so the discovery task actually finds something without any
    # extra configuration, per the user's explicit ask that discovery
    # "automatically search the internet" out of the box. Still a real
    # outbound call, so it stays an explicit, named setting (not just
    # "always on with no way to turn off") rather than unconditional.
    product_discovery_enable_google_trends: bool = Field(default=True, alias="PRODUCT_DISCOVERY_ENABLE_GOOGLE_TRENDS")
    # Module 1 extension (real internet search for trending products):
    # has the configured AI provider search the open web (Gemini's
    # google_search grounding tool) for currently trending/viral
    # products, then extracts a structured candidate list. Unlike Google
    # Trends, this is a real billed AI API call -- protected by the same
    # shared daily spend cap every other AI feature draws from
    # (app.ai.spend_tracker), and only participates when GEMINI_API_KEY
    # is actually configured. Defaults ON for the same "automatically
    # search the internet" reason as Google Trends above.
    product_discovery_enable_web_search: bool = Field(default=True, alias="PRODUCT_DISCOVERY_ENABLE_WEB_SEARCH")
    # 1688.com (Alibaba Group's domestic Chinese B2B marketplace) prices
    # in CNY, but every existing pricing formula in this app
    # (calculate_international_price/calculate_domestic_price) treats
    # `raw_cost` as a plain USD number -- silently passing a CNY price
    # through unconverted would list products at roughly 7x their
    # intended price. Same "recheck local pricing multipliers monthly
    # against actual USD/PKR supplier rates" operational convention
    # CLAUDE.md's own FX Exposure rule already establishes for the
    # Pakistan pricing formula, applied here to a second currency pair --
    # a periodically-rechecked manual rate, not a live FX API call
    # (which would be new infrastructure this app doesn't have and
    # doesn't need for a monthly-precision conversion).
    cny_to_usd_rate: float = Field(default=0.14, alias="CNY_TO_USD_RATE")

    # Module 6 extension (supplier order automation): how often
    # sync_supplier_tracking_numbers polls CJdropshipping for
    # placed-but-untracked orders -- see app.tasks.supplier_order_tasks.
    supplier_order_tracking_sync_interval_hours: int = Field(
        default=6, alias="SUPPLIER_ORDER_TRACKING_SYNC_INTERVAL_HOURS"
    )

    # Module 1 extension (post-publish lifecycle review, "Bad products?
    # -> Remove product" from the user's own pasted workflow): a
    # discovery-sourced product that's been live at least this many days
    # is judged on real sales, not guessed at -- see
    # app.services.product_lifecycle.is_underperforming. A brand-new
    # listing legitimately hasn't had traffic yet; 14 days is a
    # deliberately generous window before calling a pick a failure.
    product_lifecycle_review_after_days: int = Field(default=14, alias="PRODUCT_LIFECYCLE_REVIEW_AFTER_DAYS")
    # Fewer than this many real orders after the review window above
    # means the AI's demand/trend signal didn't pan out in reality --
    # default 1 (zero real sales in 2+ weeks is a clean "this didn't
    # work" signal, not a borderline judgment call).
    product_lifecycle_min_orders_required: int = Field(default=1, alias="PRODUCT_LIFECYCLE_MIN_ORDERS_REQUIRED")
    product_lifecycle_review_poll_interval_hours: int = Field(
        default=24, alias="PRODUCT_LIFECYCLE_REVIEW_POLL_INTERVAL_HOURS"
    )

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

    # --- 3D Model Generation Engine (Stable Fast 3D) ---
    # User's explicit ask: after enrichment/enhanced-image generation,
    # every newly published product automatically gets a real 3D model
    # (GLB) attached to it in Shopify, no human involvement -- see
    # app/integrations/three_d_generation.py and
    # app/tasks/three_d_generation_tasks.py. Defaults ON, same
    # "automatically...out of the box" convention as
    # PRODUCT_IMAGE_GENERATION_ENABLED/Google Trends/web-search discovery.
    three_d_generation_enabled: bool = Field(default=True, alias="THREE_D_GENERATION_ENABLED")
    # "huggingface" (default) -- Stability AI's own public Hugging Face
    # Space for SF3D, real GPU inference on Hugging Face's hardware, not
    # yours. User's explicit ask ("go for 3d model also without gpus").
    # Needs only a free HUGGINGFACE_API_TOKEN below, no GPU host of your
    # own. "sf3d" -- the self-hosted services/image-to-3d-api microservice,
    # for when a real dedicated GPU host exists instead.
    three_d_provider: str = Field(default="huggingface", alias="THREE_D_PROVIDER")
    # A free Hugging Face account's personal access token
    # (huggingface.co/settings/tokens) -- unlocks that account's own
    # 5-GPU-minutes/day ZeroGPU quota for calling public Spaces via
    # gradio_client, instead of the tiny, usually-exhausted anonymous
    # shared pool (2 minutes/day, confirmed live this session: an
    # unauthenticated call failed in ~3s, before ever reaching the GPU).
    huggingface_api_token: Optional[str] = Field(default=None, alias="HUGGINGFACE_API_TOKEN")
    # The real, live, public Space this app calls by default -- confirmed
    # running (`stage: RUNNING`, real `zero-a10g` hardware) via
    # huggingface.co/api/spaces/.../runtime this session. Overridable in
    # case Stability AI ever moves/renames it, or you want to point at a
    # different community SF3D Space.
    huggingface_three_d_space_id: str = Field(
        default="stabilityai/stable-fast-3d", alias="HUGGINGFACE_THREE_D_SPACE_ID"
    )
    # Which model on services/image-to-3d-api to call when
    # THREE_D_PROVIDER=sf3d -- "sf3d" (default), "trellis", or "hunyuan".
    three_d_model: str = Field(default="sf3d", alias="THREE_D_MODEL")
    three_d_api_base_url: Optional[str] = Field(default=None, alias="THREE_D_API_BASE_URL")
    three_d_api_key: Optional[str] = Field(default=None, alias="THREE_D_API_KEY")
    # "draft" / "standard" / "high" -- maps to SF3D's own texture-size/
    # remesh-option/vertex-count parameters (see
    # app/integrations/three_d_generation.py's _QUALITY_PRESETS) --
    # shared by both providers, since the HF Space exposes the same real
    # SF3D parameters as services/image-to-3d-api's /generate/sf3d
    # endpoint. "standard" balances load time against visual quality for
    # a storefront 3D viewer -- these exact preset values were chosen for
    # that tradeoff, not verified against a real generation at the time
    # they were first written (the HuggingFaceSpaceThreeDProvider path
    # now makes that verification possible without a GPU purchase).
    three_d_quality_preset: str = Field(default="standard", alias="THREE_D_QUALITY_PRESET")

    # --- Video Generation Engine (LTX-Video) ---
    # Same shape as the 3D settings above, applied to
    # app/integrations/video_generation.py /
    # app/tasks/video_generation_tasks.py: automatically generates and
    # attaches a short product-showcase video clip to every newly
    # published product, via the self-hosted
    # services/video-generation-api microservice. Defaults ON, but does
    # nothing until VIDEO_API_BASE_URL/VIDEO_API_KEY are actually
    # configured (get_video_provider returns None otherwise) -- same "no
    # free public service backs this, you deploy your own GPU host"
    # reasoning as THREE_D_GENERATION_ENABLED.
    video_generation_enabled: bool = Field(default=True, alias="VIDEO_GENERATION_ENABLED")
    # "slideshow" (default) -- a zero-GPU, no-external-service Ken Burns
    # image slideshow (see app/integrations/video_generation.py's
    # SlideshowVideoProvider), works out of the box with no further
    # config. "ltx" -- the self-hosted LTX-Video GPU microservice below,
    # for when a real GPU host exists. User's explicit ask: default to
    # the free/no-GPU option for now, switch to "ltx" once a GPU is
    # bought for production.
    video_provider: str = Field(default="slideshow", alias="VIDEO_PROVIDER")
    # SlideshowVideoProvider settings -- ignored when video_provider="ltx".
    video_slideshow_duration_seconds: float = Field(default=10.0, alias="VIDEO_SLIDESHOW_DURATION_SECONDS")
    video_slideshow_max_images: int = Field(default=3, alias="VIDEO_SLIDESHOW_MAX_IMAGES")
    # Real font file path for the text overlay -- live-verified this
    # session that relying on Pillow's font=None default is version-
    # fragile (worked under one resolved dependency set, raised under
    # another). Leave unset to use the built-in candidate-path search
    # (see _CANDIDATE_FONT_PATHS); set explicitly once you know the real
    # installed path on your production host (e.g. after `apt-get
    # install fonts-dejavu-core`).
    video_slideshow_font_path: Optional[str] = Field(default=None, alias="VIDEO_SLIDESHOW_FONT_PATH")
    # SelfHostedVideoProvider (LTX-Video) settings -- ignored when
    # video_provider="slideshow".
    video_api_base_url: Optional[str] = Field(default=None, alias="VIDEO_API_BASE_URL")
    video_api_key: Optional[str] = Field(default=None, alias="VIDEO_API_KEY")
    # "draft" / "standard" / "high" -- maps to LTX-Video's own
    # width/height/num_frames/fps/num_inference_steps parameters (see
    # app/integrations/video_generation.py's _QUALITY_PRESETS).
    # "standard" matches services/video-generation-api's own env-var
    # defaults exactly.
    video_quality_preset: str = Field(default="standard", alias="VIDEO_QUALITY_PRESET")

    # --- Real inventory tracking (found missing live this session -- a
    # user screenshot showed a real published product's variant with
    # "Inventory not tracked" in the Shopify admin) ---
    # Turns on Shopify's own inventory tracking for every variant this
    # app creates (`InventoryItem.tracked = true`) and sets a real
    # available quantity at a real store location via the modern
    # `inventorySetQuantities` mutation (confirmed via live schema
    # introspection this session: `productVariantsBulkUpdate`'s own
    # `inventoryQuantities` input only works at variant *creation* time,
    # not update -- "Inventory quantities can only be provided during
    # create" is a real error returned live when tried on an existing
    # variant, which is what this app's create_product/publish_product
    # flow always has by the time price is set).
    inventory_tracking_enabled: bool = Field(default=True, alias="INVENTORY_TRACKING_ENABLED")
    # Real supplier stock counts (Product.supplier_stock_quantity) only
    # exist once the Day 11 inventory sync daemon has synced a product at
    # least once -- a brand-new product (discovery or fresh webhook) has
    # no real number yet. This is the honestly-named placeholder used
    # until then, same "named, env-overridable, not silently invented"
    # convention as domestic_default_courier_fee_pkr. `inventoryPolicy`
    # is deliberately always set to CONTINUE (not DENY) alongside this --
    # since this number isn't a real-time supplier feed, a customer
    # ordering past it must never be silently blocked from buying.
    inventory_default_initial_quantity: int = Field(default=100, alias="INVENTORY_DEFAULT_INITIAL_QUANTITY")

    # --- AI-Powered Shopify Category Metafields ---
    # User's explicit ask: auto-populate Shopify category metafields
    # (Color, Material, Target gender, ...) -- real supplier data first
    # (Priority 1, not populated by any real supplier integration yet),
    # AI inference second (Priority 2, confidence-gated), leave blank
    # otherwise (Priority 3) -- see app/ai/attribute_inference_client.py
    # and app/tasks/attribute_inference_tasks.py.
    metafield_ai_inference_enabled: bool = Field(default=True, alias="METAFIELD_AI_INFERENCE_ENABLED")
    # User's explicit number: "Only automatically populate Shopify
    # metafields when confidence is at or above 0.90." Below this, the
    # inferred value is still recorded (for the dashboard/audit log) but
    # never written to Shopify -- see metafield_low_confidence_action.
    metafield_ai_confidence_threshold: float = Field(default=0.90, alias="METAFIELD_AI_CONFIDENCE_THRESHOLD")
    # User's explicit ask: "Leave the field empty, or send it to the
    # human review queue (depending on configuration)." "leave_blank"
    # (default) just records the low-confidence guess for visibility and
    # writes nothing; "human_review" additionally flags the row for
    # scripts/review_product_attributes.py. Regulated-category
    # (Health/Beauty/Electronics) safety-certification claims always
    # route to human review regardless of this setting or confidence --
    # see attribute_inference_tasks.py's own docstring.
    metafield_low_confidence_action: str = Field(default="leave_blank", alias="METAFIELD_LOW_CONFIDENCE_ACTION")

    # --- Observability ---
    sentry_dsn: Optional[str] = Field(default=None, alias="SENTRY_DSN")

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
