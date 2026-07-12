"""
Tests app.tasks.three_d_generation_tasks: the async core logic
(_generate_and_attach) directly, same "fake the I/O boundary" approach as
tests/test_product_pipeline_task.py -- product_repo, the 3D provider, and
ShopifyPublisher are all monkeypatched, so no real Postgres/Redis/GPU
host/Shopify is touched. The Celery-wrapped task's self.retry() plumbing
itself is intentionally not exercised here, matching how
tests/test_ad_copy_tasks.py tests its own async core directly rather than
Celery's retry machinery.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.integrations.shopify_admin import ShopifyAdminError
from app.integrations.three_d_generation import GeneratedModel, ThreeDGenerationError
from app.models.product import Product, ProductStatus
from app.schemas.enrichment import MarketLocale, ProductCategory
from app.tasks import three_d_generation_tasks as tasks_module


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
        raw_title="ceramic plant pot",
        title="Ceramic Plant Pot",
        three_d_model_url=None,
        three_d_model_source_image_url=None,
    )
    defaults.update(overrides)
    return Product(**defaults)


class _FakeSettings:
    pass


@pytest.mark.asyncio
async def test_missing_product_is_a_noop(monkeypatch):
    async def fake_get_by_id(session, product_id):
        return None

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)

    # Should return cleanly, not raise.
    await tasks_module._generate_and_attach(
        object(), 999, source_image_url="https://cdn.example.com/a.jpg", settings=_FakeSettings(), redis_client=object()
    )


@pytest.mark.asyncio
async def test_no_shopify_product_id_is_a_noop(monkeypatch):
    product = _product(shopify_product_id=None)

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    monkeypatch.setattr(
        tasks_module,
        "get_three_d_provider",
        lambda settings: pytest.fail("should not be reached"),
    )

    await tasks_module._generate_and_attach(
        object(), product.id, source_image_url="https://cdn.example.com/a.jpg", settings=_FakeSettings(), redis_client=object()
    )


@pytest.mark.asyncio
async def test_reuses_existing_model_for_unchanged_source_image(monkeypatch):
    """Dedup: reuse existing models instead of regenerating duplicates -- the user's explicit ask."""
    product = _product(
        three_d_model_url="https://3d.example.com/outputs/sf3d-existing.glb",
        three_d_model_source_image_url="https://cdn.example.com/a.jpg",
    )

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    monkeypatch.setattr(
        tasks_module, "get_three_d_provider", lambda settings: pytest.fail("should not regenerate")
    )

    await tasks_module._generate_and_attach(
        object(), product.id, source_image_url="https://cdn.example.com/a.jpg", settings=_FakeSettings(), redis_client=object()
    )


@pytest.mark.asyncio
async def test_regenerates_when_source_image_changed(monkeypatch):
    """A product with an existing model but a *different* new source image must regenerate, not skip."""
    product = _product(
        three_d_model_url="https://3d.example.com/outputs/sf3d-old.glb",
        three_d_model_source_image_url="https://cdn.example.com/old.jpg",
    )

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)

    class _FakeProvider:
        async def generate_model(self, *, image_url, product_identifier):
            assert image_url == "https://cdn.example.com/new.jpg"
            return GeneratedModel(model_url="https://3d.example.com/outputs/sf3d-new.glb")

    monkeypatch.setattr(tasks_module, "get_three_d_provider", lambda settings: _FakeProvider())

    attach_calls = []

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def attach_model_3d(self, **kwargs):
            attach_calls.append(kwargs)
            return kwargs["model_url"]

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FakePublisher)

    save_calls = []

    async def fake_save(session, product, *, model_url, source_image_url, generated_at):
        save_calls.append((model_url, source_image_url))

    monkeypatch.setattr(tasks_module.product_repo, "save_three_d_model", fake_save)

    await tasks_module._generate_and_attach(
        object(), product.id, source_image_url="https://cdn.example.com/new.jpg", settings=_FakeSettings(), redis_client=object()
    )

    assert len(attach_calls) == 1
    assert attach_calls[0]["model_url"] == "https://3d.example.com/outputs/sf3d-new.glb"
    assert attach_calls[0]["model_bytes"] is None
    assert attach_calls[0]["shopify_product_id"] == "123"
    assert save_calls == [("https://3d.example.com/outputs/sf3d-new.glb", "https://cdn.example.com/new.jpg")]


@pytest.mark.asyncio
async def test_hf_space_result_bytes_passed_through_and_attach_return_value_persisted(monkeypatch):
    """HuggingFaceSpaceThreeDProvider returns model_bytes, not model_url -- must forward both fields as-is."""
    product = _product()

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)

    class _FakeProvider:
        async def generate_model(self, *, image_url, product_identifier):
            return GeneratedModel(model_bytes=b"fake-glb-bytes")

    monkeypatch.setattr(tasks_module, "get_three_d_provider", lambda settings: _FakeProvider())

    attach_calls = []

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def attach_model_3d(self, **kwargs):
            attach_calls.append(kwargs)
            return "https://staged.shopify.com/resource-model.glb"

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FakePublisher)

    save_calls = []

    async def fake_save(session, product, *, model_url, source_image_url, generated_at):
        save_calls.append(model_url)

    monkeypatch.setattr(tasks_module.product_repo, "save_three_d_model", fake_save)

    await tasks_module._generate_and_attach(
        object(), product.id, source_image_url="https://cdn.example.com/a.jpg", settings=_FakeSettings(), redis_client=object()
    )

    assert attach_calls[0]["model_url"] is None
    assert attach_calls[0]["model_bytes"] == b"fake-glb-bytes"
    assert save_calls == ["https://staged.shopify.com/resource-model.glb"]


@pytest.mark.asyncio
async def test_provider_disabled_is_a_noop(monkeypatch):
    product = _product()

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    monkeypatch.setattr(tasks_module, "get_three_d_provider", lambda settings: None)

    save_calls = []
    monkeypatch.setattr(
        tasks_module.product_repo,
        "save_three_d_model",
        lambda *a, **kw: save_calls.append(True),
    )

    await tasks_module._generate_and_attach(
        object(), product.id, source_image_url="https://cdn.example.com/a.jpg", settings=_FakeSettings(), redis_client=object()
    )
    assert save_calls == []


@pytest.mark.asyncio
async def test_generation_failure_raises_transient_error_for_celery_retry(monkeypatch):
    product = _product()

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)

    class _FailingProvider:
        async def generate_model(self, *, image_url, product_identifier):
            raise ThreeDGenerationError("GPU host unreachable")

    monkeypatch.setattr(tasks_module, "get_three_d_provider", lambda settings: _FailingProvider())

    with pytest.raises(tasks_module._TransientThreeDError):
        await tasks_module._generate_and_attach(
            object(), product.id, source_image_url="https://cdn.example.com/a.jpg", settings=_FakeSettings(), redis_client=object()
        )


@pytest.mark.asyncio
async def test_shopify_attach_failure_raises_transient_error_for_celery_retry(monkeypatch):
    product = _product()

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)

    class _FakeProvider:
        async def generate_model(self, *, image_url, product_identifier):
            return GeneratedModel(model_url="https://3d.example.com/outputs/sf3d-new.glb")

    monkeypatch.setattr(tasks_module, "get_three_d_provider", lambda settings: _FakeProvider())

    class _FailingPublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def attach_model_3d(self, **kwargs):
            raise ShopifyAdminError("publications scope missing")

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FailingPublisher)

    with pytest.raises(tasks_module._TransientThreeDError):
        await tasks_module._generate_and_attach(
            object(), product.id, source_image_url="https://cdn.example.com/a.jpg", settings=_FakeSettings(), redis_client=object()
        )


class TestComputeRetryCountdown:
    def test_grows_exponentially(self):
        assert tasks_module._compute_retry_countdown(0) == 30
        assert tasks_module._compute_retry_countdown(1) == 60
        assert tasks_module._compute_retry_countdown(2) == 120
        assert tasks_module._compute_retry_countdown(3) == 240

    def test_caps_at_max_delay(self):
        assert tasks_module._compute_retry_countdown(20) == tasks_module.RETRY_MAX_DELAY_SECONDS
