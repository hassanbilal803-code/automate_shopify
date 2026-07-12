"""
Tests the pipeline orchestration logic in _process_product_created_async by
monkeypatching the repository layer (product_repo.*), the enrichment client,
and the Shopify publisher -- the same "fake the I/O boundary" approach used
for the webhook tests. This exercises every branch (quality-filter deletion,
regulated-category review hold, publish success, transient vs. permanent
enrichment failure) without a live Postgres/Redis/AI-provider/Shopify.

`create_async_engine`/`redis.from_url` inside the task are lazy (no network
call until first query), and since every repository function that would
touch them is monkeypatched here, no real connection is ever attempted.
"""
from __future__ import annotations

from decimal import Decimal

import httpx
import pytest

from app.ai.enrichment_client import EnrichmentRefused, EnrichmentValidationError
from app.ai.spend_tracker import AISpendCapExceeded
from app.integrations.shopify_admin import ShopifyAdminError
from app.models.product import Product, ProductStatus
from app.schemas.enrichment import EnrichedListing, MarketLocale, ProductCategory
from app.tasks import product_pipeline as pipeline_module


def _install_pollinations_transport(monkeypatch):
    """
    The two "image generation enabled" tests below exercise the real
    PollinationsImageProvider, which now actually pre-fetches each image
    URL (see app/integrations/image_generation.py's own docstring) --
    mocks that fetch (and the real ~15s-per-image spacing sleep) so
    these stay fast, offline unit tests, same MockTransport pattern as
    tests/test_shopify_admin.py.
    """
    import app.integrations.image_generation as image_generation_module

    original_client = httpx.AsyncClient

    def _client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(lambda request: httpx.Response(200, content=b"fake-jpeg-bytes"))
        return original_client(*args, **kwargs)

    monkeypatch.setattr(image_generation_module.httpx, "AsyncClient", _client_factory)

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(image_generation_module.asyncio, "sleep", _no_sleep)


def _product(**overrides) -> Product:
    defaults = dict(
        id=1,
        source_product_id="123",
        market=MarketLocale.INTERNATIONAL,
        category=ProductCategory.HOME,
        status=ProductStatus.PENDING_ENRICHMENT,
        raw_cost=Decimal("5.00"),
        currency="USD",
        raw_image_urls=["https://cdn.example.com/a.jpg"],
        raw_title="wireless charger",
        raw_description="desc",
        enrichment_attempts=0,
        reviewed_at=None,
        needs_shopify_product_creation=False,
    )
    defaults.update(overrides)
    return Product(**defaults)


def _listing(**overrides) -> EnrichedListing:
    defaults = dict(
        source_product_id="123",
        market=MarketLocale.INTERNATIONAL,
        category=ProductCategory.HOME,
        title="Fast Wireless Charging Pad",
        bullet_points=["Fast charging", "Compact design", "Wide compatibility"],
        seo_search_terms=["wireless charger", "qi charger", "fast pad"],
        meta_title="Fast Wireless Charging Pad - Buy Now",
        meta_description="Charge your phone fast with our compact, wide-compatibility wireless charging pad. Free shipping.",
        image_alt_texts=["Wireless charging pad on a desk"],
        faqs=[
            {"question": "Is this compatible with my phone?", "answer": "Yes, it works with all Qi-enabled phones."},
            {"question": "How fast does it charge?", "answer": "Up to 15W fast charging on supported devices."},
        ],
    )
    defaults.update(overrides)
    return EnrichedListing(**defaults)


class _FakeSettings:
    enrichment_max_attempts = 5
    # 0.0 so existing tests deterministically take the normal publish
    # path -- dedicated tests below override this to exercise sampling.
    enrichment_review_sample_rate = 0.0
    enrichment_requeue_stale_after_minutes = 30
    domestic_default_courier_fee_pkr = 200.0
    domestic_cost_multiplier = 2.2
    domestic_rto_buffer_pkr = 250
    domestic_rounding_increment_pkr = 50
    intl_cost_multiplier = 3.0
    intl_flat_fee_usd = 4.99
    database_url = "postgresql+asyncpg://u:p@localhost/db"
    redis_url = "redis://localhost:6379/0"
    # Off by default here -- existing create_product tests below assert on
    # product.raw_image_urls being passed through unchanged; a dedicated
    # test turns this on to exercise the generated-image path specifically.
    product_image_generation_enabled = False
    product_image_generation_count = 3
    inventory_tracking_enabled = True
    inventory_default_initial_quantity = 100


@pytest.fixture(autouse=True)
def _wire_common_fakes(monkeypatch):
    monkeypatch.setattr(pipeline_module, "get_settings", lambda: _FakeSettings())

    async def fake_record_attempt(session, product):
        product.enrichment_attempts += 1

    monkeypatch.setattr(pipeline_module.product_repo, "record_enrichment_attempt", fake_record_attempt)

    calls = {"apply_enrichment": None, "apply_pricing": None, "mark_deleted": None,
             "mark_pending_review": False, "mark_published": None, "mark_enrichment_failed": None,
             "mark_reviewed": False}

    async def fake_apply_enrichment(session, product, **kwargs):
        calls["apply_enrichment"] = kwargs
        # Mirrors the real product_repo.apply_enrichment's attribute
        # writes -- _quality_price_review_and_publish now reads
        # title/bullet_points/seo_search_terms/requires_full_review
        # directly off `product` (so a resume-after-review call can read
        # them without a separately-parsed EnrichedListing), so the fake
        # needs to actually set them, not just record the call.
        product.title = kwargs["title"]
        product.bullet_points = kwargs["bullet_points"]
        product.seo_search_terms = kwargs["seo_search_terms"]
        product.requires_full_review = kwargs["requires_full_review"]

    async def fake_apply_pricing(session, product, *, listed_price):
        calls["apply_pricing"] = listed_price

    async def fake_mark_deleted(session, product, *, reason):
        calls["mark_deleted"] = reason

    async def fake_mark_pending_review(session, product):
        calls["mark_pending_review"] = True

    async def fake_mark_published(session, product, *, shopify_product_id):
        calls["mark_published"] = shopify_product_id

    async def fake_mark_enrichment_failed(session, product, *, error):
        calls["mark_enrichment_failed"] = error

    async def fake_mark_reviewed(session, product):
        calls["mark_reviewed"] = True
        product.reviewed_at = "2026-01-01T00:00:00+00:00"

    monkeypatch.setattr(pipeline_module.product_repo, "apply_enrichment", fake_apply_enrichment)
    monkeypatch.setattr(pipeline_module.product_repo, "apply_pricing", fake_apply_pricing)
    monkeypatch.setattr(pipeline_module.product_repo, "mark_deleted", fake_mark_deleted)
    monkeypatch.setattr(pipeline_module.product_repo, "mark_pending_review", fake_mark_pending_review)
    monkeypatch.setattr(pipeline_module.product_repo, "mark_published", fake_mark_published)
    monkeypatch.setattr(pipeline_module.product_repo, "mark_enrichment_failed", fake_mark_enrichment_failed)
    monkeypatch.setattr(pipeline_module.product_repo, "mark_reviewed", fake_mark_reviewed)

    # Day 18: publish success enqueues ad-copy generation -- fake .delay()
    # so a successful publish path in these tests doesn't reach real Redis.
    import app.tasks.ad_copy_tasks as ad_copy_tasks_module

    monkeypatch.setattr(ad_copy_tasks_module.generate_ad_copy_for_product, "delay", lambda *a, **kw: None)

    # 3D Model Generation Engine: same reasoning -- publish success also
    # enqueues generate_three_d_model_for_product; fake .delay() so these
    # tests don't reach real Redis, and record the call args so a
    # dedicated test below can assert on which image URL was chosen.
    import app.tasks.three_d_generation_tasks as three_d_tasks_module

    three_d_delay_calls = []
    monkeypatch.setattr(
        three_d_tasks_module.generate_three_d_model_for_product,
        "delay",
        lambda *a, **kw: three_d_delay_calls.append((a, kw)),
    )
    calls["three_d_delay_calls"] = three_d_delay_calls

    # Video Generation Engine: same reasoning, applied to the sibling
    # generate_product_video_for_product task that's enqueued alongside
    # 3D generation.
    import app.tasks.video_generation_tasks as video_tasks_module

    video_delay_calls = []
    monkeypatch.setattr(
        video_tasks_module.generate_product_video_for_product,
        "delay",
        lambda *a, **kw: video_delay_calls.append((a, kw)),
    )
    calls["video_delay_calls"] = video_delay_calls

    return calls


def _patch_session(monkeypatch, product):
    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def commit(self):
            pass

    class _FakeEngine:
        async def dispose(self):
            pass

    monkeypatch.setattr(pipeline_module, "create_async_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(pipeline_module, "AsyncSession", lambda *a, **kw: _FakeSession())

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(pipeline_module.product_repo, "get_by_id", fake_get_by_id)

    class _FakeRedisClient:
        async def aclose(self):
            pass

    monkeypatch.setattr(pipeline_module.redis, "from_url", lambda *a, **kw: _FakeRedisClient())


@pytest.mark.asyncio
async def test_happy_path_publishes(monkeypatch, _wire_common_fakes):
    calls = _wire_common_fakes
    product = _product()
    _patch_session(monkeypatch, product)

    async def fake_enrich(product, *, redis_client, settings):
        return _listing()

    monkeypatch.setattr(pipeline_module, "enrich_product", fake_enrich)

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def publish_product(self, **kwargs):
            return "gid://shopify/Product/123"

    monkeypatch.setattr(pipeline_module, "ShopifyPublisher", _FakePublisher)

    await pipeline_module._process_product_created_async(product.id)

    assert calls["apply_enrichment"]["title"] == "Fast Wireless Charging Pad"
    assert calls["apply_pricing"] is not None
    assert calls["mark_published"] == "gid://shopify/Product/123"
    assert calls["mark_deleted"] is None
    assert calls["mark_pending_review"] is False

    # 3D Model Generation Engine: publish success enqueues generation
    # unconditionally (the task itself decides whether to actually do
    # anything) using the product's first available image as the "best
    # available image" -- here that's raw_image_urls[0] since this
    # product isn't a discovery-sourced one (no generated photo to prefer).
    assert len(calls["three_d_delay_calls"]) == 1
    three_d_args, three_d_kwargs = calls["three_d_delay_calls"][0]
    assert three_d_args == (product.id,)
    assert three_d_kwargs == {"source_image_url": "https://cdn.example.com/a.jpg"}

    # Video Generation Engine: enqueued alongside 3D generation, the
    # full image_urls list (unlike 3D's single-image anchor -- the
    # slideshow provider can use more than one), plus the product title
    # for prompt-building/text overlay.
    assert len(calls["video_delay_calls"]) == 1
    video_args, video_kwargs = calls["video_delay_calls"][0]
    assert video_args == (product.id,)
    assert video_kwargs == {
        "source_image_urls": ["https://cdn.example.com/a.jpg"],
        "product_title": "Fast Wireless Charging Pad",
    }


@pytest.mark.asyncio
async def test_discovery_sourced_product_calls_create_product_not_publish_product(monkeypatch, _wire_common_fakes):
    """
    Module 1 (autonomous product discovery): a product with
    needs_shopify_product_creation=True doesn't exist on Shopify yet --
    the pipeline must call create_product (productCreate), never
    publish_product (productUpdate-only, which would silently fail
    against a product_id that was never a real Shopify product).
    """
    calls = _wire_common_fakes
    product = _product(needs_shopify_product_creation=True, source_product_id="cjdropshipping:CJ123")
    _patch_session(monkeypatch, product)

    async def fake_enrich(product, *, redis_client, settings):
        return _listing()

    monkeypatch.setattr(pipeline_module, "enrich_product", fake_enrich)

    create_calls = []
    publish_calls = []

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def create_product(self, **kwargs):
            create_calls.append(kwargs)
            return "gid://shopify/Product/999"

        async def publish_product(self, **kwargs):
            publish_calls.append(kwargs)
            return "gid://shopify/Product/123"

    monkeypatch.setattr(pipeline_module, "ShopifyPublisher", _FakePublisher)

    await pipeline_module._process_product_created_async(product.id)

    assert len(create_calls) == 1
    assert publish_calls == []
    assert create_calls[0]["image_urls"] == product.raw_image_urls
    assert calls["mark_published"] == "gid://shopify/Product/999"


@pytest.mark.asyncio
async def test_discovery_sourced_product_uses_generated_images_when_enabled(monkeypatch, _wire_common_fakes):
    """
    User's explicit ask: real professional photos instead of the
    discovery source's own (often low-quality/irrelevant) image. When
    enabled, create_product must receive the generated URLs -- and
    alt-text generated fresh for them, not the stale alt-text written
    for the original source images (see product_pipeline.py's own
    comment on why those two lists can't just be reused together).
    """

    class _EnabledSettings(_FakeSettings):
        product_image_generation_enabled = True
        product_image_generation_count = 2

    monkeypatch.setattr(pipeline_module, "get_settings", lambda: _EnabledSettings())
    _install_pollinations_transport(monkeypatch)

    product = _product(
        needs_shopify_product_creation=True,
        source_product_id="cjdropshipping:CJ123",
        raw_image_urls=["https://supplier.example.com/low-quality.jpg"],
    )
    _patch_session(monkeypatch, product)

    async def fake_enrich(product, *, redis_client, settings):
        return _listing()

    monkeypatch.setattr(pipeline_module, "enrich_product", fake_enrich)

    create_calls = []

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def create_product(self, **kwargs):
            create_calls.append(kwargs)
            return "gid://shopify/Product/999"

    monkeypatch.setattr(pipeline_module, "ShopifyPublisher", _FakePublisher)

    await pipeline_module._process_product_created_async(product.id)

    assert len(create_calls) == 1
    generated_urls = create_calls[0]["image_urls"]
    assert generated_urls != ["https://supplier.example.com/low-quality.jpg"]
    assert len(generated_urls) == 2
    assert all(url.startswith("https://image.pollinations.ai/prompt/") for url in generated_urls)
    assert create_calls[0]["image_alt_texts"] == [product.title, product.title]

    # 3D Model Generation Engine: "highest-quality available image" means
    # the generated professional photo here, not the supplier's own
    # low-quality one -- generated_urls[0] is what create_product also
    # received as its first image.
    three_d_args, three_d_kwargs = _wire_common_fakes["three_d_delay_calls"][0]
    assert three_d_kwargs["source_image_url"] == generated_urls[0]
    assert three_d_kwargs["source_image_url"] != "https://supplier.example.com/low-quality.jpg"

    video_args, video_kwargs = _wire_common_fakes["video_delay_calls"][0]
    assert video_kwargs["source_image_urls"] == generated_urls


@pytest.mark.asyncio
async def test_duplicate_run_on_already_processed_product_is_a_noop(monkeypatch, _wire_common_fakes):
    """
    Idempotency guard added alongside this session's requeue-stale-
    enrichment sweep: a duplicate `process_product_created.delay()` for a
    product that isn't (or is no longer) PENDING_ENRICHMENT -- because a
    worker backlog let the original enqueue and a sweep-triggered re-
    enqueue both eventually run -- must not re-call the AI provider or re-attempt
    publish a second time.
    """
    calls = _wire_common_fakes
    product = _product(status=ProductStatus.ACTIVE, title="Already Live Widget")
    _patch_session(monkeypatch, product)

    def _boom(*a, **kw):
        raise AssertionError("must not re-enrich a product that's no longer pending_enrichment")

    monkeypatch.setattr(pipeline_module, "enrich_product", _boom)

    await pipeline_module._process_product_created_async(product.id)

    assert calls["apply_enrichment"] is None
    assert calls["mark_published"] is None
    assert calls["mark_deleted"] is None


@pytest.mark.asyncio
async def test_quality_filter_deletes_product(monkeypatch, _wire_common_fakes):
    calls = _wire_common_fakes
    product = _product(raw_image_urls=[])  # no images -> fails quality filter
    _patch_session(monkeypatch, product)

    async def fake_enrich(product, *, redis_client, settings):
        return _listing()

    monkeypatch.setattr(pipeline_module, "enrich_product", fake_enrich)

    await pipeline_module._process_product_created_async(product.id)

    assert calls["mark_deleted"] is not None
    assert "missing_images" in calls["mark_deleted"]
    assert calls["mark_published"] is None


@pytest.mark.asyncio
async def test_discovery_product_with_no_source_images_generates_before_quality_filter(monkeypatch, _wire_common_fakes):
    """
    Regression: image generation used to run only at the create_product
    call site, *after* the quality filter already ran against
    product.raw_image_urls -- a discovery candidate with zero source
    images (a real, live-found case) was auto-deleted as missing_images
    before ever getting a chance at a generated photo. Generation must
    happen first when it's the whole reason a product without any
    source image should still be publishable.
    """

    class _EnabledSettings(_FakeSettings):
        product_image_generation_enabled = True
        product_image_generation_count = 2

    monkeypatch.setattr(pipeline_module, "get_settings", lambda: _EnabledSettings())
    _install_pollinations_transport(monkeypatch)

    product = _product(needs_shopify_product_creation=True, raw_image_urls=[])
    _patch_session(monkeypatch, product)

    async def fake_enrich(product, *, redis_client, settings):
        return _listing()

    monkeypatch.setattr(pipeline_module, "enrich_product", fake_enrich)

    create_calls = []

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def create_product(self, **kwargs):
            create_calls.append(kwargs)
            return "gid://shopify/Product/999"

    monkeypatch.setattr(pipeline_module, "ShopifyPublisher", _FakePublisher)

    await pipeline_module._process_product_created_async(product.id)

    assert _wire_common_fakes["mark_deleted"] is None
    assert len(create_calls) == 1
    assert len(create_calls[0]["image_urls"]) == 2
    assert _wire_common_fakes["mark_published"] == "gid://shopify/Product/999"


@pytest.mark.asyncio
async def test_regulated_category_held_for_review(monkeypatch, _wire_common_fakes):
    calls = _wire_common_fakes
    product = _product(category=ProductCategory.HEALTH)
    _patch_session(monkeypatch, product)

    async def fake_enrich(product, *, redis_client, settings):
        return _listing(category=ProductCategory.HEALTH)

    monkeypatch.setattr(pipeline_module, "enrich_product", fake_enrich)

    await pipeline_module._process_product_created_async(product.id)

    assert calls["mark_pending_review"] is True
    assert calls["mark_published"] is None


@pytest.mark.asyncio
async def test_non_regulated_product_sampled_for_review_when_random_draw_is_low(monkeypatch, _wire_common_fakes):
    """Day 8 [HIGH]: even a non-regulated (HOME) listing can be sampled into the review queue."""
    calls = _wire_common_fakes
    product = _product(category=ProductCategory.HOME)
    _patch_session(monkeypatch, product)

    async def fake_enrich(product, *, redis_client, settings):
        return _listing(category=ProductCategory.HOME)

    monkeypatch.setattr(pipeline_module, "enrich_product", fake_enrich)
    # Force settings.enrichment_review_sample_rate to 1.0 for this test only.
    fake_settings = _FakeSettings()
    fake_settings.enrichment_review_sample_rate = 1.0
    monkeypatch.setattr(pipeline_module, "get_settings", lambda: fake_settings)

    await pipeline_module._process_product_created_async(product.id)

    assert calls["mark_pending_review"] is True
    assert calls["mark_published"] is None


@pytest.mark.asyncio
async def test_non_regulated_product_not_sampled_publishes_normally(monkeypatch, _wire_common_fakes):
    calls = _wire_common_fakes
    product = _product(category=ProductCategory.HOME)
    _patch_session(monkeypatch, product)

    async def fake_enrich(product, *, redis_client, settings):
        return _listing(category=ProductCategory.HOME)

    monkeypatch.setattr(pipeline_module, "enrich_product", fake_enrich)
    fake_settings = _FakeSettings()
    fake_settings.enrichment_review_sample_rate = 0.0
    monkeypatch.setattr(pipeline_module, "get_settings", lambda: fake_settings)

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def publish_product(self, **kwargs):
            return "gid://shopify/Product/123"

    monkeypatch.setattr(pipeline_module, "ShopifyPublisher", _FakePublisher)

    await pipeline_module._process_product_created_async(product.id)

    assert calls["mark_pending_review"] is False
    assert calls["mark_published"] is not None


@pytest.mark.asyncio
async def test_already_reviewed_product_is_never_sampled_again(monkeypatch, _wire_common_fakes):
    """A product with reviewed_at already set (a human already looked at it) must not be re-sampled."""
    calls = _wire_common_fakes
    product = _product(category=ProductCategory.HOME, reviewed_at="2026-01-01T00:00:00Z")
    _patch_session(monkeypatch, product)

    async def fake_enrich(product, *, redis_client, settings):
        return _listing(category=ProductCategory.HOME)

    monkeypatch.setattr(pipeline_module, "enrich_product", fake_enrich)
    fake_settings = _FakeSettings()
    fake_settings.enrichment_review_sample_rate = 1.0  # would always sample if not already reviewed
    monkeypatch.setattr(pipeline_module, "get_settings", lambda: fake_settings)

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def publish_product(self, **kwargs):
            return "gid://shopify/Product/123"

    monkeypatch.setattr(pipeline_module, "ShopifyPublisher", _FakePublisher)

    await pipeline_module._process_product_created_async(product.id)

    assert calls["mark_pending_review"] is False
    assert calls["mark_published"] is not None


@pytest.mark.asyncio
async def test_permanent_enrichment_failure_marks_failed(monkeypatch, _wire_common_fakes):
    calls = _wire_common_fakes
    product = _product()
    _patch_session(monkeypatch, product)

    async def fake_enrich(product, *, redis_client, settings):
        raise EnrichmentValidationError("bad output")

    monkeypatch.setattr(pipeline_module, "enrich_product", fake_enrich)

    await pipeline_module._process_product_created_async(product.id)

    assert calls["mark_enrichment_failed"] == "bad output"


@pytest.mark.asyncio
async def test_transient_ai_provider_error_raises_for_celery_retry(monkeypatch, _wire_common_fakes):
    from app.ai.enrichment_client import EnrichmentError

    product = _product()
    _patch_session(monkeypatch, product)

    async def fake_enrich(product, *, redis_client, settings):
        raise EnrichmentError("rate limited")

    monkeypatch.setattr(pipeline_module, "enrich_product", fake_enrich)

    with pytest.raises(pipeline_module._TransientPipelineError):
        await pipeline_module._process_product_created_async(product.id)


@pytest.mark.asyncio
async def test_spend_cap_raises_transient_with_long_countdown(monkeypatch, _wire_common_fakes):
    product = _product()
    _patch_session(monkeypatch, product)

    async def fake_enrich(product, *, redis_client, settings):
        raise AISpendCapExceeded(Decimal("25"), Decimal("25"))

    monkeypatch.setattr(pipeline_module, "enrich_product", fake_enrich)

    with pytest.raises(pipeline_module._TransientPipelineError) as exc_info:
        await pipeline_module._process_product_created_async(product.id)
    assert exc_info.value.countdown == pipeline_module.SPEND_CAP_RETRY_COUNTDOWN_SECONDS


@pytest.mark.asyncio
async def test_exceeding_max_attempts_marks_failed_without_calling_ai_provider(monkeypatch, _wire_common_fakes):
    calls = _wire_common_fakes
    product = _product(enrichment_attempts=10)
    _patch_session(monkeypatch, product)

    def _boom(*a, **kw):
        raise AssertionError("should not call enrich_product past max attempts")

    monkeypatch.setattr(pipeline_module, "enrich_product", _boom)

    await pipeline_module._process_product_created_async(product.id)

    assert calls["mark_enrichment_failed"] is not None


@pytest.mark.asyncio
async def test_shopify_publish_failure_marks_failed(monkeypatch, _wire_common_fakes):
    calls = _wire_common_fakes
    product = _product()
    _patch_session(monkeypatch, product)

    async def fake_enrich(product, *, redis_client, settings):
        return _listing()

    monkeypatch.setattr(pipeline_module, "enrich_product", fake_enrich)

    class _FailingPublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def publish_product(self, **kwargs):
            raise ShopifyAdminError("userErrors: bad title")

    monkeypatch.setattr(pipeline_module, "ShopifyPublisher", _FailingPublisher)

    await pipeline_module._process_product_created_async(product.id)

    assert calls["mark_enrichment_failed"] is not None
    assert "publish failed" in calls["mark_enrichment_failed"]


@pytest.mark.asyncio
async def test_resume_product_not_found_returns_message(monkeypatch, _wire_common_fakes):
    async def fake_get_by_id(session, product_id):
        return None

    monkeypatch.setattr(pipeline_module.product_repo, "get_by_id", fake_get_by_id)
    _patch_session_only(monkeypatch)

    result = await pipeline_module.resume_reviewed_product_async(999)
    assert "not found" in result


@pytest.mark.asyncio
async def test_resume_product_not_in_draft_returns_message(monkeypatch, _wire_common_fakes):
    product = _product(status=ProductStatus.ACTIVE, title="Already Live Widget")
    _patch_session(monkeypatch, product)

    result = await pipeline_module.resume_reviewed_product_async(product.id)
    assert "not held for review" in result
    assert _wire_common_fakes["mark_reviewed"] is False


@pytest.mark.asyncio
async def test_resume_product_with_no_enrichment_returns_message(monkeypatch, _wire_common_fakes):
    product = _product(status=ProductStatus.DRAFT, title=None)
    _patch_session(monkeypatch, product)

    result = await pipeline_module.resume_reviewed_product_async(product.id)
    assert "no enrichment output" in result
    assert _wire_common_fakes["mark_reviewed"] is False


@pytest.mark.asyncio
async def test_resume_reviewed_product_publishes_without_recalling_ai_provider(monkeypatch, _wire_common_fakes):
    calls = _wire_common_fakes
    product = _product(
        status=ProductStatus.DRAFT,
        title="Previously Enriched Widget",
        bullet_points=["a", "b", "c"],
        seo_search_terms=["x", "y", "z"],
        requires_full_review=True,
        reviewed_at=None,
    )
    _patch_session(monkeypatch, product)

    def _boom(*a, **kw):
        raise AssertionError("resume must not re-call enrich_product")

    monkeypatch.setattr(pipeline_module, "enrich_product", _boom)

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def publish_product(self, **kwargs):
            return "gid://shopify/Product/999"

    monkeypatch.setattr(pipeline_module, "ShopifyPublisher", _FakePublisher)

    result = await pipeline_module.resume_reviewed_product_async(product.id)

    assert calls["mark_reviewed"] is True
    assert calls["mark_published"] == "gid://shopify/Product/999"
    assert "approved and resumed" in result


@pytest.mark.asyncio
async def test_reject_product_not_found_returns_message(monkeypatch, _wire_common_fakes):
    async def fake_get_by_id(session, product_id):
        return None

    monkeypatch.setattr(pipeline_module.product_repo, "get_by_id", fake_get_by_id)
    _patch_session_only(monkeypatch)

    result = await pipeline_module.reject_reviewed_product_async(999, reason="bad title")
    assert "not found" in result


@pytest.mark.asyncio
async def test_reject_product_not_in_draft_returns_message(monkeypatch, _wire_common_fakes):
    product = _product(status=ProductStatus.ACTIVE, title="Already Live Widget")
    _patch_session(monkeypatch, product)

    result = await pipeline_module.reject_reviewed_product_async(product.id, reason="bad title")
    assert "not held for review" in result
    assert _wire_common_fakes["mark_deleted"] is None


@pytest.mark.asyncio
async def test_reject_held_product_marks_deleted_with_reason(monkeypatch, _wire_common_fakes):
    calls = _wire_common_fakes
    product = _product(status=ProductStatus.DRAFT, title="Sketchy Health Claim Widget")
    _patch_session(monkeypatch, product)

    result = await pipeline_module.reject_reviewed_product_async(product.id, reason="unsubstantiated health claim")

    assert calls["mark_deleted"] is not None
    assert "unsubstantiated health claim" in calls["mark_deleted"]
    assert "rejected" in result


def _patch_session_only(monkeypatch):
    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def commit(self):
            pass

    class _FakeEngine:
        async def dispose(self):
            pass

    monkeypatch.setattr(pipeline_module, "create_async_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(pipeline_module, "AsyncSession", lambda *a, **kw: _FakeSession())

    class _FakeRedisClient:
        async def aclose(self):
            pass

    monkeypatch.setattr(pipeline_module.redis, "from_url", lambda *a, **kw: _FakeRedisClient())


@pytest.mark.asyncio
async def test_requeue_stale_pending_enrichment_products_reenqueues_each_one(monkeypatch, _wire_common_fakes):
    _patch_session_only(monkeypatch)

    stale_products = [_product(id=101), _product(id=102)]

    captured_cutoff = {}

    async def fake_list_never_attempted(session, *, older_than, limit=500):
        captured_cutoff["older_than"] = older_than
        return stale_products

    monkeypatch.setattr(
        pipeline_module.product_repo, "list_never_attempted_pending_enrichment", fake_list_never_attempted
    )

    enqueued = []
    monkeypatch.setattr(pipeline_module.process_product_created, "delay", lambda product_id: enqueued.append(product_id))

    count = await pipeline_module._requeue_stale_pending_enrichment_products_async()

    assert count == 2
    assert enqueued == [101, 102]
    assert "older_than" in captured_cutoff


@pytest.mark.asyncio
async def test_requeue_stale_pending_enrichment_products_with_none_stale_enqueues_nothing(
    monkeypatch, _wire_common_fakes
):
    _patch_session_only(monkeypatch)

    async def fake_list_never_attempted(session, *, older_than, limit=500):
        return []

    monkeypatch.setattr(
        pipeline_module.product_repo, "list_never_attempted_pending_enrichment", fake_list_never_attempted
    )

    def _boom(*a, **kw):
        raise AssertionError("must not enqueue anything when nothing is stale")

    monkeypatch.setattr(pipeline_module.process_product_created, "delay", _boom)

    count = await pipeline_module._requeue_stale_pending_enrichment_products_async()
    assert count == 0
