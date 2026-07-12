"""
Tests app.tasks.attribute_inference_tasks: the async core logic
(_infer_and_write) directly, same "fake the I/O boundary" approach as
tests/test_three_d_generation_tasks.py -- product_repo, product_attribute_repo,
infer_product_attributes, and ShopifyPublisher are all monkeypatched, so no
real Postgres/Redis/Gemini/Shopify is touched.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.ai.attribute_inference_client import AttributeInferenceDraft, AttributeInferenceRefused, InferredAttribute
from app.integrations.shopify_admin import ShopifyAdminError
from app.models.product import Product, ProductStatus
from app.models.product_attribute import AttributeSource, AttributeWritePath, ProductAttributeValue
from app.schemas.enrichment import MarketLocale, ProductCategory
from app.tasks import attribute_inference_tasks as tasks_module


@pytest.fixture(autouse=True)
def _no_taxonomy_lookup_by_default(monkeypatch):
    """
    `_infer_and_write` fetches real Shopify taxonomy color/pattern values
    (via ShopifyPublisher) before calling AI inference whenever color or
    pattern still needs inferring -- most tests below fake ShopifyPublisher
    with a bare stub that doesn't implement that lookup, so short-circuit
    it to empty lists by default. `test_fetches_and_passes_valid_color_pattern_names`
    overrides this to exercise the real wiring.
    """

    async def _fake_fetch(settings, redis_client):
        return [], []

    monkeypatch.setattr(tasks_module, "_fetch_valid_color_pattern_names", _fake_fetch)


def _product(**overrides) -> Product:
    defaults = dict(
        id=1,
        source_product_id="123",
        shopify_product_id="123",
        market=MarketLocale.INTERNATIONAL,
        category=ProductCategory.HOME,
        status=ProductStatus.ACTIVE,
        raw_cost=Decimal("5.00"),
        currency="USD",
        raw_image_urls=["https://cdn.example.com/a.jpg"],
        raw_title="bamboo cutting board",
        title="Bamboo Cutting Board",
    )
    defaults.update(overrides)
    return Product(**defaults)


class _FakeSettings:
    metafield_ai_inference_enabled = True
    metafield_ai_confidence_threshold = 0.90
    metafield_low_confidence_action = "human_review"
    gemini_model = "gemini-3.5-flash"


def _row(**overrides) -> ProductAttributeValue:
    defaults = dict(
        id=1,
        product_id=1,
        attribute_key="material",
        value="Bamboo Wood",
        source=AttributeSource.AI,
        write_path=AttributeWritePath.CUSTOM_METAFIELD,
        confidence=None,
        written_to_shopify=False,
        requires_human_review=False,
    )
    defaults.update(overrides)
    return ProductAttributeValue(**defaults)


def _patch_repo_defaults(monkeypatch, *, existing_rows=None, saved=None, marked_written=None):
    existing_rows = existing_rows if existing_rows is not None else []
    saved = saved if saved is not None else []
    marked_written = marked_written if marked_written is not None else []

    async def fake_list_by_product(session, product_id):
        return existing_rows

    async def fake_save(session, *, product_id, attribute_key, value, source, write_path, **kwargs):
        row = _row(
            id=len(saved) + 100,
            product_id=product_id,
            attribute_key=attribute_key,
            value=value,
            source=source,
            write_path=write_path,
            **kwargs,
        )
        saved.append(row)
        return row

    async def fake_get_by_product_and_key(session, *, product_id, attribute_key):
        for row in saved:
            if row.attribute_key == attribute_key:
                return row
        return None

    async def fake_mark_written(session, row):
        row.written_to_shopify = True
        row.requires_human_review = False
        marked_written.append(row)

    monkeypatch.setattr(tasks_module.product_attribute_repo, "list_by_product", fake_list_by_product)
    monkeypatch.setattr(tasks_module.product_attribute_repo, "save_attribute_value", fake_save)
    monkeypatch.setattr(tasks_module.product_attribute_repo, "get_by_product_and_key", fake_get_by_product_and_key)
    monkeypatch.setattr(tasks_module.product_attribute_repo, "mark_written_to_shopify", fake_mark_written)
    return saved, marked_written


@pytest.mark.asyncio
async def test_missing_product_is_a_noop(monkeypatch):
    async def fake_get_by_id(session, product_id):
        return None

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)

    await tasks_module._infer_and_write(object(), 999, settings=_FakeSettings(), redis_client=object())


@pytest.mark.asyncio
async def test_no_shopify_product_id_is_a_noop(monkeypatch):
    product = _product(shopify_product_id=None)

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    monkeypatch.setattr(
        tasks_module, "infer_product_attributes", lambda *a, **kw: pytest.fail("should not be reached")
    )

    await tasks_module._infer_and_write(object(), product.id, settings=_FakeSettings(), redis_client=object())


@pytest.mark.asyncio
async def test_inference_disabled_is_a_noop(monkeypatch):
    async def fake_get_by_id(session, product_id):
        pytest.fail("should not even load the product once inference is disabled")

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)

    settings = _FakeSettings()
    settings.metafield_ai_inference_enabled = False
    await tasks_module._infer_and_write(object(), 1, settings=settings, redis_client=object())


@pytest.mark.asyncio
async def test_high_confidence_attribute_writes_to_shopify_and_is_marked_written(monkeypatch):
    product = _product()

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    saved, marked_written = _patch_repo_defaults(monkeypatch)

    draft = AttributeInferenceDraft(material=InferredAttribute(value="Bamboo Wood", confidence=0.99))

    async def fake_infer(product_, *, redis_client, settings, **kwargs):
        return draft

    monkeypatch.setattr(tasks_module, "infer_product_attributes", fake_infer)

    attach_calls = []

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def attach_category_metafields(self, *, shopify_product_id, attributes):
            attach_calls.append((shopify_product_id, attributes))
            return {key: "custom_metafield" for key in attributes}

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FakePublisher)

    await tasks_module._infer_and_write(object(), product.id, settings=_FakeSettings(), redis_client=object())

    assert attach_calls == [("123", {"material": "Bamboo Wood"})]
    assert len(marked_written) == 1
    assert marked_written[0].attribute_key == "material"
    material_row = next(r for r in saved if r.attribute_key == "material")
    assert material_row.requires_human_review is False


@pytest.mark.asyncio
async def test_low_confidence_attribute_held_for_human_review_and_not_written(monkeypatch):
    product = _product()

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    saved, marked_written = _patch_repo_defaults(monkeypatch)

    draft = AttributeInferenceDraft(pattern=InferredAttribute(value="Striped", confidence=0.55))

    async def fake_infer(product_, *, redis_client, settings, **kwargs):
        return draft

    monkeypatch.setattr(tasks_module, "infer_product_attributes", fake_infer)
    monkeypatch.setattr(
        tasks_module, "ShopifyPublisher", lambda *a, **kw: pytest.fail("must not write a below-threshold attribute")
    )

    await tasks_module._infer_and_write(object(), product.id, settings=_FakeSettings(), redis_client=object())

    assert marked_written == []
    pattern_row = next(r for r in saved if r.attribute_key == "pattern")
    assert pattern_row.requires_human_review is True
    assert pattern_row.written_to_shopify is False


@pytest.mark.asyncio
async def test_regulated_category_safety_certifications_always_requires_human_review(monkeypatch):
    """Even a 0.99-confidence safety-certification claim on a regulated product must never auto-write."""
    product = _product(category=ProductCategory.ELECTRONICS)

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    saved, marked_written = _patch_repo_defaults(monkeypatch)

    draft = AttributeInferenceDraft(
        safety_certifications=InferredAttribute(value="CE certified, RoHS compliant", confidence=0.99)
    )

    async def fake_infer(product_, *, redis_client, settings, **kwargs):
        return draft

    monkeypatch.setattr(tasks_module, "infer_product_attributes", fake_infer)
    monkeypatch.setattr(
        tasks_module,
        "ShopifyPublisher",
        lambda *a, **kw: pytest.fail("must never auto-write a regulated-category safety certification"),
    )

    await tasks_module._infer_and_write(object(), product.id, settings=_FakeSettings(), redis_client=object())

    assert marked_written == []
    row = next(r for r in saved if r.attribute_key == "safety_certifications")
    assert row.requires_human_review is True
    assert row.written_to_shopify is False


@pytest.mark.asyncio
async def test_non_regulated_category_safety_certifications_can_still_auto_write(monkeypatch):
    """Sanity check on the above: the regulated-category override is specific to REGULATED_CATEGORIES, not a blanket rule."""
    product = _product(category=ProductCategory.HOME)

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    saved, marked_written = _patch_repo_defaults(monkeypatch)

    draft = AttributeInferenceDraft(safety_certifications=InferredAttribute(value="FSC certified wood", confidence=0.95))

    async def fake_infer(product_, *, redis_client, settings, **kwargs):
        return draft

    monkeypatch.setattr(tasks_module, "infer_product_attributes", fake_infer)

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def attach_category_metafields(self, *, shopify_product_id, attributes):
            return {key: "custom_metafield" for key in attributes}

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FakePublisher)

    await tasks_module._infer_and_write(object(), product.id, settings=_FakeSettings(), redis_client=object())

    assert len(marked_written) == 1


@pytest.mark.asyncio
async def test_supplier_provided_attribute_always_wins_and_skips_ai_for_that_key(monkeypatch):
    product = _product()
    product.supplier_attributes = {"color": "Forest Green"}

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    saved, marked_written = _patch_repo_defaults(monkeypatch)

    infer_calls = []

    async def fake_infer(product_, *, redis_client, settings, **kwargs):
        infer_calls.append(True)
        return AttributeInferenceDraft()

    monkeypatch.setattr(tasks_module, "infer_product_attributes", fake_infer)

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def attach_category_metafields(self, *, shopify_product_id, attributes):
            return {key: "category_metafield" for key in attributes}

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FakePublisher)

    await tasks_module._infer_and_write(object(), product.id, settings=_FakeSettings(), redis_client=object())

    color_row = next(r for r in saved if r.attribute_key == "color")
    assert color_row.source == AttributeSource.SUPPLIER
    assert color_row.value == "Forest Green"
    assert color_row.confidence is None
    assert len(marked_written) == 1


@pytest.mark.asyncio
async def test_ai_refusal_does_not_crash_and_simply_writes_nothing(monkeypatch):
    product = _product()

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    saved, marked_written = _patch_repo_defaults(monkeypatch)

    async def fake_infer(product_, *, redis_client, settings, **kwargs):
        raise AttributeInferenceRefused("SAFETY")

    monkeypatch.setattr(tasks_module, "infer_product_attributes", fake_infer)
    monkeypatch.setattr(tasks_module, "ShopifyPublisher", lambda *a, **kw: pytest.fail("nothing to write"))

    await tasks_module._infer_and_write(object(), product.id, settings=_FakeSettings(), redis_client=object())

    assert saved == []
    assert marked_written == []


@pytest.mark.asyncio
async def test_shopify_write_failure_raises_transient_error_for_celery_retry(monkeypatch):
    product = _product()

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    _patch_repo_defaults(monkeypatch)

    draft = AttributeInferenceDraft(material=InferredAttribute(value="Bamboo Wood", confidence=0.99))

    async def fake_infer(product_, *, redis_client, settings, **kwargs):
        return draft

    monkeypatch.setattr(tasks_module, "infer_product_attributes", fake_infer)

    class _FailingPublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def attach_category_metafields(self, *, shopify_product_id, attributes):
            raise ShopifyAdminError("boom")

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FailingPublisher)

    with pytest.raises(tasks_module._TransientAttributeInferenceError):
        await tasks_module._infer_and_write(object(), product.id, settings=_FakeSettings(), redis_client=object())


@pytest.mark.asyncio
async def test_fetches_and_passes_valid_color_pattern_names_when_color_or_pattern_pending(monkeypatch):
    """
    Real, live-caught bug this grounds: an ungrounded inference for a
    "sunset projection lamp" returned `color="Sunset (Warm Orange/Red)"`
    -- a name that could never match a real Shopify taxonomy value, so it
    silently fell back to a custom metafield instead of the true Category
    metafield. `_infer_and_write` must fetch the real allowed names first
    and pass them through to `infer_product_attributes`.
    """
    product = _product()

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    _patch_repo_defaults(monkeypatch)

    async def fake_fetch(settings, redis_client):
        return ["Black", "White", "Brown"], ["Solid", "Striped"]

    monkeypatch.setattr(tasks_module, "_fetch_valid_color_pattern_names", fake_fetch)

    infer_calls = []

    async def fake_infer(product_, *, redis_client, settings, valid_colors=None, valid_patterns=None):
        infer_calls.append((valid_colors, valid_patterns))
        return AttributeInferenceDraft()

    monkeypatch.setattr(tasks_module, "infer_product_attributes", fake_infer)

    await tasks_module._infer_and_write(object(), product.id, settings=_FakeSettings(), redis_client=object())

    assert infer_calls == [(["Black", "White", "Brown"], ["Solid", "Striped"])]


@pytest.mark.asyncio
async def test_does_not_fetch_taxonomy_values_when_color_and_pattern_already_recorded(monkeypatch):
    """Avoids an unnecessary live Shopify call when neither color nor pattern still needs inferring."""
    product = _product()
    existing = [
        _row(attribute_key="color", value="Black", write_path=AttributeWritePath.CATEGORY_METAFIELD),
        _row(attribute_key="pattern", value="Solid", write_path=AttributeWritePath.CATEGORY_METAFIELD),
    ]

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    _patch_repo_defaults(monkeypatch, existing_rows=existing)

    async def fake_fetch(settings, redis_client):
        pytest.fail("must not fetch taxonomy values when color/pattern are already recorded")

    monkeypatch.setattr(tasks_module, "_fetch_valid_color_pattern_names", fake_fetch)

    async def fake_infer(product_, *, redis_client, settings, valid_colors=None, valid_patterns=None):
        assert valid_colors == []
        assert valid_patterns == []
        return AttributeInferenceDraft(material=InferredAttribute(value="Bamboo Wood", confidence=0.9))

    monkeypatch.setattr(tasks_module, "infer_product_attributes", fake_infer)

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def attach_category_metafields(self, *, shopify_product_id, attributes):
            return {key: "custom_metafield" for key in attributes}

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FakePublisher)

    await tasks_module._infer_and_write(object(), product.id, settings=_FakeSettings(), redis_client=object())


class TestComputeRetryCountdown:
    def test_grows_exponentially(self):
        assert tasks_module._compute_retry_countdown(0) == 30
        assert tasks_module._compute_retry_countdown(1) == 60
        assert tasks_module._compute_retry_countdown(2) == 120

    def test_caps_at_max_delay(self):
        assert tasks_module._compute_retry_countdown(20) == tasks_module.RETRY_MAX_DELAY_SECONDS
