"""Tests app.integrations.image_generation.

generate_image_urls is async and actually pre-fetches each URL now (see
that module's own docstring for why -- Pollinations' real Cloudflare
edge cache is what makes a pre-warmed URL reliable when Shopify fetches
it later) -- httpx.AsyncClient is mocked via httpx.MockTransport (same
pattern as tests/test_shopify_admin.py), and `asyncio.sleep` is
monkeypatched so these tests don't actually wait through the real
~15s-per-image spacing.
"""
from __future__ import annotations

import urllib.parse

import httpx
import pytest

from app.core.config import Settings
from app.integrations.image_generation import (
    ImageGenerationError,
    PollinationsImageProvider,
    get_image_provider,
)


def _settings(**overrides) -> Settings:
    defaults = dict(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost/db",
        REDIS_URL="redis://localhost:6379/0",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _install_transport(monkeypatch, handler):
    import app.integrations.image_generation as module

    original_client = httpx.AsyncClient

    def _client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", _client_factory)


def _no_sleep(monkeypatch):
    import app.integrations.image_generation as module

    async def _fake_sleep(_seconds):
        return None

    monkeypatch.setattr(module.asyncio, "sleep", _fake_sleep)


class TestPollinationsImageProvider:
    @pytest.mark.asyncio
    async def test_generates_and_prewarms_requested_count_of_distinct_urls(self, monkeypatch):
        _no_sleep(monkeypatch)
        fetched = []

        def handler(request: httpx.Request) -> httpx.Response:
            fetched.append(str(request.url))
            return httpx.Response(200, content=b"fake-jpeg-bytes")

        _install_transport(monkeypatch, handler)
        urls = await PollinationsImageProvider().generate_image_urls(product_title="Ceramic Plant Pot", count=3)

        assert len(urls) == 3
        assert len(set(urls)) == 3  # distinct seeds -> distinct URLs, not the same image 3x
        assert fetched == urls  # every returned URL was actually pre-fetched

    @pytest.mark.asyncio
    async def test_url_contains_styled_encoded_prompt(self, monkeypatch):
        _no_sleep(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"fake-jpeg-bytes")

        _install_transport(monkeypatch, handler)
        urls = await PollinationsImageProvider().generate_image_urls(product_title="Ceramic Plant Pot", count=1)
        decoded = urllib.parse.unquote(urls[0])
        assert "Ceramic Plant Pot" in decoded
        assert "premium e-commerce product photography" in decoded

    @pytest.mark.asyncio
    async def test_different_images_use_different_shot_angles(self, monkeypatch):
        _no_sleep(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"fake-jpeg-bytes")

        _install_transport(monkeypatch, handler)
        urls = await PollinationsImageProvider().generate_image_urls(product_title="Widget", count=3)
        decoded = [urllib.parse.unquote(u) for u in urls]
        assert "hero shot" in decoded[0]
        assert "three-quarter angle" in decoded[1]
        assert "close-up detail" in decoded[2]

    @pytest.mark.asyncio
    async def test_url_uses_real_pollinations_base_and_params(self, monkeypatch):
        _no_sleep(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"fake-jpeg-bytes")

        _install_transport(monkeypatch, handler)
        urls = await PollinationsImageProvider().generate_image_urls(product_title="Widget", count=1)
        assert urls[0].startswith("https://image.pollinations.ai/prompt/")
        assert "nologo=true" in urls[0]
        assert "model=flux" in urls[0]

    @pytest.mark.asyncio
    async def test_empty_title_raises(self):
        with pytest.raises(ImageGenerationError, match="product_title"):
            await PollinationsImageProvider().generate_image_urls(product_title="", count=1)

    @pytest.mark.asyncio
    async def test_zero_count_raises(self):
        with pytest.raises(ImageGenerationError, match="count"):
            await PollinationsImageProvider().generate_image_urls(product_title="Widget", count=0)

    @pytest.mark.asyncio
    async def test_one_failed_prewarm_is_skipped_not_fatal(self, monkeypatch):
        """Best-effort: one bad generation shouldn't sink the whole batch if others succeed."""
        _no_sleep(monkeypatch)
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            if len(calls) == 2:
                return httpx.Response(200, content=b"")  # empty response, same real failure mode found live
            return httpx.Response(200, content=b"fake-jpeg-bytes")

        _install_transport(monkeypatch, handler)
        urls = await PollinationsImageProvider().generate_image_urls(product_title="Widget", count=3)
        assert len(urls) == 2

    @pytest.mark.asyncio
    async def test_all_prewarms_failing_raises(self, monkeypatch):
        _no_sleep(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"")

        _install_transport(monkeypatch, handler)
        with pytest.raises(ImageGenerationError, match="could not generate any images"):
            await PollinationsImageProvider().generate_image_urls(product_title="Widget", count=2)


class TestGetImageProvider:
    def test_disabled_returns_none(self):
        assert get_image_provider(_settings(PRODUCT_IMAGE_GENERATION_ENABLED=False)) is None

    def test_enabled_returns_pollinations_provider(self):
        provider = get_image_provider(_settings(PRODUCT_IMAGE_GENERATION_ENABLED=True))
        assert isinstance(provider, PollinationsImageProvider)
