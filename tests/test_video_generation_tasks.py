"""
Tests app.tasks.video_generation_tasks: the async core logic
(_generate_and_attach) directly, same "fake the I/O boundary" approach as
tests/test_three_d_generation_tasks.py.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.integrations.shopify_admin import ShopifyAdminError
from app.integrations.video_generation import GeneratedVideo, VideoGenerationError
from app.models.product import Product, ProductStatus
from app.schemas.enrichment import MarketLocale, ProductCategory
from app.tasks import video_generation_tasks as tasks_module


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
        product_video_url=None,
        product_video_source_image_url=None,
    )
    defaults.update(overrides)
    return Product(**defaults)


class _FakeSettings:
    pass


class TestDedupKey:
    def test_joins_urls(self):
        assert tasks_module._dedup_key(["https://a", "https://b"]) == "https://a|https://b"

    def test_single_url(self):
        assert tasks_module._dedup_key(["https://a"]) == "https://a"

    def test_truncates_to_column_size(self):
        urls = [f"https://cdn.example.com/{'x' * 100}/{i}.jpg" for i in range(20)]
        key = tasks_module._dedup_key(urls)
        assert len(key) <= 1000


@pytest.mark.asyncio
async def test_missing_product_is_a_noop(monkeypatch):
    async def fake_get_by_id(session, product_id):
        return None

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)

    await tasks_module._generate_and_attach(
        object(),
        999,
        source_image_urls=["https://cdn.example.com/a.jpg"],
        product_title="Widget",
        settings=_FakeSettings(),
        redis_client=object(),
    )


@pytest.mark.asyncio
async def test_no_shopify_product_id_is_a_noop(monkeypatch):
    product = _product(shopify_product_id=None)

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    monkeypatch.setattr(tasks_module, "get_video_provider", lambda settings: pytest.fail("should not be reached"))

    await tasks_module._generate_and_attach(
        object(),
        product.id,
        source_image_urls=["https://cdn.example.com/a.jpg"],
        product_title="Widget",
        settings=_FakeSettings(),
        redis_client=object(),
    )


@pytest.mark.asyncio
async def test_reuses_existing_video_for_unchanged_source_image_set(monkeypatch):
    product = _product(
        product_video_url="https://video.example.com/outputs/i2v-existing.mp4",
        product_video_source_image_url="https://cdn.example.com/a.jpg|https://cdn.example.com/b.jpg",
    )

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    monkeypatch.setattr(tasks_module, "get_video_provider", lambda settings: pytest.fail("should not regenerate"))

    await tasks_module._generate_and_attach(
        object(),
        product.id,
        source_image_urls=["https://cdn.example.com/a.jpg", "https://cdn.example.com/b.jpg"],
        product_title="Widget",
        settings=_FakeSettings(),
        redis_client=object(),
    )


@pytest.mark.asyncio
async def test_regenerates_when_source_image_set_changed(monkeypatch):
    product = _product(
        product_video_url="https://video.example.com/outputs/i2v-old.mp4",
        product_video_source_image_url="https://cdn.example.com/old.jpg",
    )

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)

    class _FakeProvider:
        async def generate_product_video(self, *, image_urls, product_title, product_identifier):
            assert image_urls == ["https://cdn.example.com/new.jpg"]
            assert product_title == "Ceramic Plant Pot"
            return GeneratedVideo(video_url="https://video.example.com/outputs/i2v-new.mp4")

    monkeypatch.setattr(tasks_module, "get_video_provider", lambda settings: _FakeProvider())

    attach_calls = []

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def attach_product_video(self, **kwargs):
            attach_calls.append(kwargs)
            return kwargs["video_url"]

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FakePublisher)

    save_calls = []

    async def fake_save(session, product, *, video_url, source_image_url, generated_at):
        save_calls.append((video_url, source_image_url))

    monkeypatch.setattr(tasks_module.product_repo, "save_product_video", fake_save)

    await tasks_module._generate_and_attach(
        object(),
        product.id,
        source_image_urls=["https://cdn.example.com/new.jpg"],
        product_title="Ceramic Plant Pot",
        settings=_FakeSettings(),
        redis_client=object(),
    )

    assert len(attach_calls) == 1
    assert attach_calls[0]["video_url"] == "https://video.example.com/outputs/i2v-new.mp4"
    assert attach_calls[0]["video_bytes"] is None
    assert attach_calls[0]["shopify_product_id"] == "123"
    assert save_calls == [("https://video.example.com/outputs/i2v-new.mp4", "https://cdn.example.com/new.jpg")]


@pytest.mark.asyncio
async def test_slideshow_result_bytes_passed_through_and_attach_return_value_persisted(monkeypatch):
    """
    SlideshowVideoProvider returns `video_bytes`, not `video_url` -- the
    task must forward both fields as-is (attach_product_video decides
    what to do with them), and persist whatever URL
    attach_product_video actually resolved (the staged-upload
    resourceUrl), not a placeholder.
    """
    product = _product()

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)

    class _FakeProvider:
        async def generate_product_video(self, *, image_urls, product_title, product_identifier):
            return GeneratedVideo(video_bytes=b"fake-mp4-bytes")

    monkeypatch.setattr(tasks_module, "get_video_provider", lambda settings: _FakeProvider())

    attach_calls = []

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def attach_product_video(self, **kwargs):
            attach_calls.append(kwargs)
            return "https://staged.shopify.com/resource-123.mp4"

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FakePublisher)

    save_calls = []

    async def fake_save(session, product, *, video_url, source_image_url, generated_at):
        save_calls.append(video_url)

    monkeypatch.setattr(tasks_module.product_repo, "save_product_video", fake_save)

    await tasks_module._generate_and_attach(
        object(),
        product.id,
        source_image_urls=["https://cdn.example.com/a.jpg"],
        product_title="Ceramic Plant Pot",
        settings=_FakeSettings(),
        redis_client=object(),
    )

    assert attach_calls[0]["video_url"] is None
    assert attach_calls[0]["video_bytes"] == b"fake-mp4-bytes"
    assert save_calls == ["https://staged.shopify.com/resource-123.mp4"]


@pytest.mark.asyncio
async def test_provider_disabled_is_a_noop(monkeypatch):
    product = _product()

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    monkeypatch.setattr(tasks_module, "get_video_provider", lambda settings: None)

    save_calls = []
    monkeypatch.setattr(
        tasks_module.product_repo, "save_product_video", lambda *a, **kw: save_calls.append(True)
    )

    await tasks_module._generate_and_attach(
        object(),
        product.id,
        source_image_urls=["https://cdn.example.com/a.jpg"],
        product_title="Widget",
        settings=_FakeSettings(),
        redis_client=object(),
    )
    assert save_calls == []


@pytest.mark.asyncio
async def test_generation_failure_raises_transient_error_for_celery_retry(monkeypatch):
    product = _product()

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)

    class _FailingProvider:
        async def generate_product_video(self, *, image_urls, product_title, product_identifier):
            raise VideoGenerationError("GPU host unreachable")

    monkeypatch.setattr(tasks_module, "get_video_provider", lambda settings: _FailingProvider())

    with pytest.raises(tasks_module._TransientVideoError):
        await tasks_module._generate_and_attach(
            object(),
            product.id,
            source_image_urls=["https://cdn.example.com/a.jpg"],
            product_title="Widget",
            settings=_FakeSettings(),
            redis_client=object(),
        )


@pytest.mark.asyncio
async def test_shopify_attach_failure_raises_transient_error_for_celery_retry(monkeypatch):
    product = _product()

    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)

    class _FakeProvider:
        async def generate_product_video(self, *, image_urls, product_title, product_identifier):
            return GeneratedVideo(video_url="https://video.example.com/outputs/i2v-new.mp4")

    monkeypatch.setattr(tasks_module, "get_video_provider", lambda settings: _FakeProvider())

    class _FailingPublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def attach_product_video(self, **kwargs):
            raise ShopifyAdminError("publications scope missing")

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FailingPublisher)

    with pytest.raises(tasks_module._TransientVideoError):
        await tasks_module._generate_and_attach(
            object(),
            product.id,
            source_image_urls=["https://cdn.example.com/a.jpg"],
            product_title="Widget",
            settings=_FakeSettings(),
            redis_client=object(),
        )


class TestComputeRetryCountdown:
    def test_grows_exponentially(self):
        assert tasks_module._compute_retry_countdown(0) == 30
        assert tasks_module._compute_retry_countdown(1) == 60
        assert tasks_module._compute_retry_countdown(2) == 120

    def test_caps_at_max_delay(self):
        assert tasks_module._compute_retry_countdown(20) == tasks_module.RETRY_MAX_DELAY_SECONDS
