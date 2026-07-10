"""
Tests the ad-copy generation/rewrite-loop orchestration in
_generate_compliant_ad_copy_async by monkeypatching the repository layer
and the Claude client -- same "fake the I/O boundary" approach used for
the product pipeline and WhatsApp task tests.
"""
from __future__ import annotations

import asyncio

import pytest

from app.ai.ad_copy_client import AdCopyRefused, ClaudeAdCopyDraft
from app.ai.spend_tracker import ClaudeSpendCapExceeded
from app.models.ad_copy import AdCopyComplianceStatus
from app.models.product import Product, ProductStatus
from app.schemas.enrichment import MarketLocale, ProductCategory
from app.tasks import ad_copy_tasks as tasks_module


def _product(**overrides) -> Product:
    defaults = dict(
        id=1,
        source_product_id="123",
        market=MarketLocale.INTERNATIONAL,
        category=ProductCategory.HOME,
        status=ProductStatus.ACTIVE,
        raw_cost=None,
        currency="USD",
        raw_image_urls=[],
        raw_title="widget",
        title="Fast Wireless Charging Pad",
        bullet_points=["Fast charging", "Compact", "Durable"],
        requires_full_review=False,
    )
    defaults.update(overrides)
    return Product(**defaults)


class _FakeSettings:
    database_url = "postgresql+asyncpg://u:p@localhost/db"
    redis_url = "redis://localhost:6379/0"
    ad_copy_max_rewrite_attempts = 3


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


class _FakeRedisClient:
    async def aclose(self):
        pass


@pytest.fixture(autouse=True)
def _wire_common(monkeypatch):
    monkeypatch.setattr(tasks_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(tasks_module, "create_async_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(tasks_module, "AsyncSession", lambda *a, **kw: _FakeSession())
    monkeypatch.setattr(tasks_module.redis, "from_url", lambda *a, **kw: _FakeRedisClient())

    created = {}

    async def fake_create_ad_copy(session, **kwargs):
        created.update(kwargs)

    monkeypatch.setattr(tasks_module.ad_copy_repo, "create_ad_copy", fake_create_ad_copy)
    return created


def _wire_product(monkeypatch, product):
    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)


def test_product_not_found_is_a_noop(monkeypatch, _wire_common):
    async def fake_get_by_id(session, product_id):
        return None

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    asyncio.run(tasks_module._generate_compliant_ad_copy_async(999))
    assert _wire_common == {}


def test_compliant_on_first_try(monkeypatch, _wire_common):
    _wire_product(monkeypatch, _product())

    async def fake_generate(product, *, redis_client, settings):
        return ClaudeAdCopyDraft(headline="Fast Wireless Charging Pad", body="Charges your phone quickly.")

    monkeypatch.setattr(tasks_module, "generate_ad_copy", fake_generate)

    asyncio.run(tasks_module._generate_compliant_ad_copy_async(1))

    assert _wire_common["compliance_status"] == AdCopyComplianceStatus.COMPLIANT
    assert _wire_common["rewrite_attempts"] == 0
    assert _wire_common["requires_full_review"] is False


def test_regulated_category_product_propagates_requires_full_review(monkeypatch, _wire_common):
    """
    Production bar: "no direct LLM-to-storefront path in regulated
    categories" -- passing the keyword filter (COMPLIANT) must not be
    conflated with "ready to use" for a regulated-category product.
    """
    _wire_product(monkeypatch, _product(category=ProductCategory.HEALTH, requires_full_review=True))

    async def fake_generate(product, *, redis_client, settings):
        return ClaudeAdCopyDraft(headline="Fast Wireless Charging Pad", body="Charges your phone quickly.")

    monkeypatch.setattr(tasks_module, "generate_ad_copy", fake_generate)

    asyncio.run(tasks_module._generate_compliant_ad_copy_async(1))

    assert _wire_common["compliance_status"] == AdCopyComplianceStatus.COMPLIANT
    assert _wire_common["requires_full_review"] is True


def test_non_compliant_then_rewritten_to_compliant(monkeypatch, _wire_common):
    _wire_product(monkeypatch, _product())

    async def fake_generate(product, *, redis_client, settings):
        return ClaudeAdCopyDraft(headline="Guaranteed Results Charger", body="This miracle cure for dead phones.")

    async def fake_rewrite(*, previous_headline, previous_body, violated_keyword, redis_client, settings):
        return ClaudeAdCopyDraft(headline="Reliable Fast Charger", body="Charges your phone efficiently.")

    monkeypatch.setattr(tasks_module, "generate_ad_copy", fake_generate)
    monkeypatch.setattr(tasks_module, "rewrite_ad_copy", fake_rewrite)

    asyncio.run(tasks_module._generate_compliant_ad_copy_async(1))

    assert _wire_common["compliance_status"] == AdCopyComplianceStatus.COMPLIANT
    assert _wire_common["rewrite_attempts"] == 1
    assert _wire_common["headline"] == "Reliable Fast Charger"


def test_exhausts_rewrite_attempts_marks_needs_review(monkeypatch, _wire_common):
    _wire_product(monkeypatch, _product())

    async def fake_generate(product, *, redis_client, settings):
        return ClaudeAdCopyDraft(headline="Guaranteed Results Charger", body="This miracle cure for dead phones.")

    async def fake_rewrite(*, previous_headline, previous_body, violated_keyword, redis_client, settings):
        # Always still violates -- simulates Claude failing to remove the term.
        return ClaudeAdCopyDraft(headline="Guaranteed Results Charger V2", body="This miracle cure remains.")

    monkeypatch.setattr(tasks_module, "generate_ad_copy", fake_generate)
    monkeypatch.setattr(tasks_module, "rewrite_ad_copy", fake_rewrite)

    asyncio.run(tasks_module._generate_compliant_ad_copy_async(1))

    assert _wire_common["compliance_status"] == AdCopyComplianceStatus.NEEDS_REVIEW
    assert _wire_common["rewrite_attempts"] == 3


def test_generation_refusal_is_a_noop(monkeypatch, _wire_common):
    _wire_product(monkeypatch, _product())

    async def fake_generate(product, *, redis_client, settings):
        raise AdCopyRefused("cyber")

    monkeypatch.setattr(tasks_module, "generate_ad_copy", fake_generate)

    asyncio.run(tasks_module._generate_compliant_ad_copy_async(1))
    assert _wire_common == {}


def test_spend_cap_raises_transient_with_long_countdown(monkeypatch, _wire_common):
    _wire_product(monkeypatch, _product())

    async def fake_generate_raiser(product, *, redis_client, settings):
        from decimal import Decimal

        raise ClaudeSpendCapExceeded(Decimal("25"), Decimal("25"))

    monkeypatch.setattr(tasks_module, "generate_ad_copy", fake_generate_raiser)

    with pytest.raises(tasks_module._TransientAdCopyError) as exc_info:
        asyncio.run(tasks_module._generate_compliant_ad_copy_async(1))
    assert exc_info.value.countdown == tasks_module.SPEND_CAP_RETRY_COUNTDOWN_SECONDS
