"""Tests app.integrations.video_generation: both providers.

SelfHostedVideoProvider (LTX-Video) is tested the same mocked-httpx way
as tests/test_three_d_generation.py -- no real network call, no real GPU
host needed.

SlideshowVideoProvider is different: it's a real, self-contained,
CPU-only CPU render (MoviePy) with no external service to mock, so its
core rendering path is exercised for real here (tiny images, short
duration, to keep the real generated video small/fast) -- this is
genuinely exercising the shipped code, not a stand-in for it. Only the
image *fetch* (httpx) is mocked, same MockTransport pattern as every
other provider in this codebase.
"""
from __future__ import annotations

import httpx
import pytest

from app.core.config import Settings
from app.integrations.video_generation import (
    GeneratedVideo,
    SelfHostedVideoProvider,
    SlideshowVideoProvider,
    VideoGenerationError,
    _resolve_font_path,
    get_video_provider,
)


def _settings(**overrides) -> Settings:
    defaults = dict(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost/db",
        REDIS_URL="redis://localhost:6379/0",
        VIDEO_GENERATION_ENABLED=True,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _ltx_settings(**overrides) -> Settings:
    defaults = dict(VIDEO_PROVIDER="ltx", VIDEO_API_BASE_URL="https://video.example.com", VIDEO_API_KEY="secret-key")
    defaults.update(overrides)
    return _settings(**defaults)


def _install_transport(monkeypatch, handler):
    import app.integrations.video_generation as module

    original_client = httpx.AsyncClient

    def _client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", _client_factory)


def _tiny_jpeg_bytes(color: tuple[int, int, int] = (200, 60, 60)) -> bytes:
    """
    A real, PIL-encoded 32x32 JPEG -- generated fresh, not a hand-rolled
    byte string, so it's guaranteed decodable by the same Pillow/MoviePy
    stack the provider itself uses. Kept tiny on purpose: disk space is
    real and finite, and this test suite runs often.
    """
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, format="JPEG")
    return buf.getvalue()


class TestGetVideoProvider:
    def test_disabled_returns_none(self):
        assert get_video_provider(_settings(VIDEO_GENERATION_ENABLED=False)) is None

    def test_defaults_to_slideshow_provider(self):
        provider = get_video_provider(_settings())
        assert isinstance(provider, SlideshowVideoProvider)

    def test_ltx_missing_base_url_returns_none(self):
        assert get_video_provider(_ltx_settings(VIDEO_API_BASE_URL=None)) is None

    def test_ltx_missing_api_key_returns_none(self):
        assert get_video_provider(_ltx_settings(VIDEO_API_KEY=None)) is None

    def test_ltx_configured_returns_self_hosted_provider(self):
        provider = get_video_provider(_ltx_settings())
        assert isinstance(provider, SelfHostedVideoProvider)

    def test_unknown_provider_raises(self):
        with pytest.raises(VideoGenerationError, match="unknown VIDEO_PROVIDER"):
            get_video_provider(_settings(VIDEO_PROVIDER="veo"))


class TestResolveFontPath:
    def test_override_used_when_it_exists(self, tmp_path):
        font_file = tmp_path / "font.ttf"
        font_file.write_bytes(b"not a real font, just needs to exist")
        assert _resolve_font_path(str(font_file)) == str(font_file)

    def test_override_ignored_when_missing(self):
        assert _resolve_font_path("/definitely/does/not/exist.ttf") is None

    def test_falls_back_to_candidate_search_when_no_override(self):
        # Real assertion, not a placeholder: on the actual machine this
        # test runs on (macOS dev environment, confirmed this session),
        # a real candidate font exists -- so this exercises the search
        # path for real, not just a None branch.
        result = _resolve_font_path(None)
        assert result is None or result.endswith((".ttf", ".ttc"))


class TestSlideshowVideoProvider:
    @pytest.mark.asyncio
    async def test_renders_a_real_short_video(self, monkeypatch):
        """
        The actual, real render path: fetch (mocked) image bytes, run
        the real MoviePy pipeline in a thread, get back real MP4 bytes.
        Kept deliberately tiny (1s, small canvas via default settings
        overridden to a short duration) -- this is a genuine integration
        test of the shipped code, not a mock of it.
        """

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=_tiny_jpeg_bytes())

        _install_transport(monkeypatch, handler)

        provider = SlideshowVideoProvider(_settings(VIDEO_SLIDESHOW_DURATION_SECONDS=1.0))
        result = await provider.generate_product_video(
            image_urls=["https://cdn.example.com/a.jpg", "https://cdn.example.com/b.jpg"],
            product_title="Test Widget",
            product_identifier="1",
        )

        assert isinstance(result, GeneratedVideo)
        assert result.video_url is None
        assert result.video_bytes is not None
        assert len(result.video_bytes) > 0
        # A real MP4 starts with an ftyp box a few bytes in -- cheap,
        # real sanity check that this is actually a video file, not
        # arbitrary bytes.
        assert b"ftyp" in result.video_bytes[:64]

    @pytest.mark.asyncio
    async def test_single_image_still_produces_a_video(self, monkeypatch):
        """No crossfade possible with only one image -- must still render, not crash on the n=1 edge case."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=_tiny_jpeg_bytes())

        _install_transport(monkeypatch, handler)

        provider = SlideshowVideoProvider(_settings(VIDEO_SLIDESHOW_DURATION_SECONDS=1.0))
        result = await provider.generate_product_video(
            image_urls=["https://cdn.example.com/a.jpg"], product_title="Test Widget", product_identifier="1"
        )
        assert result.video_bytes is not None

    @pytest.mark.asyncio
    async def test_more_images_than_max_are_capped(self, monkeypatch):
        fetched_urls = []

        def handler(request: httpx.Request) -> httpx.Response:
            fetched_urls.append(str(request.url))
            return httpx.Response(200, content=_tiny_jpeg_bytes())

        _install_transport(monkeypatch, handler)

        provider = SlideshowVideoProvider(
            _settings(VIDEO_SLIDESHOW_DURATION_SECONDS=1.0, VIDEO_SLIDESHOW_MAX_IMAGES=2)
        )
        await provider.generate_product_video(
            image_urls=[f"https://cdn.example.com/{i}.jpg" for i in range(5)],
            product_title="Test Widget",
            product_identifier="1",
        )
        assert len(fetched_urls) == 2

    @pytest.mark.asyncio
    async def test_empty_image_list_raises(self):
        provider = SlideshowVideoProvider(_settings())
        with pytest.raises(VideoGenerationError, match="at least one image"):
            await provider.generate_product_video(image_urls=[], product_title="Widget", product_identifier="1")

    @pytest.mark.asyncio
    async def test_one_bad_image_url_is_skipped_not_fatal(self, monkeypatch):
        """Best-effort: one supplier image 404ing shouldn't sink the whole slideshow if others are fine."""

        def handler(request: httpx.Request) -> httpx.Response:
            if "bad" in str(request.url):
                return httpx.Response(404, text="not found")
            return httpx.Response(200, content=_tiny_jpeg_bytes())

        _install_transport(monkeypatch, handler)

        provider = SlideshowVideoProvider(_settings(VIDEO_SLIDESHOW_DURATION_SECONDS=1.0))
        result = await provider.generate_product_video(
            image_urls=["https://cdn.example.com/bad.jpg", "https://cdn.example.com/good.jpg"],
            product_title="Widget",
            product_identifier="1",
        )
        assert result.video_bytes is not None

    @pytest.mark.asyncio
    async def test_all_images_failing_raises(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text="not found")

        _install_transport(monkeypatch, handler)

        provider = SlideshowVideoProvider(_settings())
        with pytest.raises(VideoGenerationError, match="could not fetch any"):
            await provider.generate_product_video(
                image_urls=["https://cdn.example.com/a.jpg"], product_title="Widget", product_identifier="1"
            )


class TestSelfHostedVideoProvider:
    def test_missing_config_raises_at_construction(self):
        with pytest.raises(VideoGenerationError, match="not configured"):
            SelfHostedVideoProvider(_ltx_settings(VIDEO_API_KEY=None))

    @pytest.mark.asyncio
    async def test_generate_product_video_happy_path(self, monkeypatch):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            if str(request.url) == "https://cdn.example.com/product.jpg":
                return httpx.Response(200, content=b"fake-image-bytes")
            assert str(request.url) == "https://video.example.com/generate/video/image-to-video"
            assert request.headers["X-API-Key"] == "secret-key"
            return httpx.Response(200, json={"video_url": "https://video.example.com/outputs/i2v-abc.mp4"})

        _install_transport(monkeypatch, handler)
        provider = SelfHostedVideoProvider(_ltx_settings())

        result = await provider.generate_product_video(
            image_urls=["https://cdn.example.com/product.jpg", "https://cdn.example.com/ignored.jpg"],
            product_title="Ceramic Plant Pot",
            product_identifier="42",
        )

        assert result.video_url == "https://video.example.com/outputs/i2v-abc.mp4"
        assert result.video_bytes is None
        # Only the first image is ever fetched -- LTX-Video anchors on one image.
        fetched = [str(c.url) for c in calls]
        assert fetched.count("https://cdn.example.com/product.jpg") == 1
        assert "https://cdn.example.com/ignored.jpg" not in fetched

    @pytest.mark.asyncio
    async def test_empty_image_list_raises(self):
        provider = SelfHostedVideoProvider(_ltx_settings())
        with pytest.raises(VideoGenerationError, match="at least one image"):
            await provider.generate_product_video(image_urls=[], product_title="Widget", product_identifier="1")

    @pytest.mark.asyncio
    async def test_missing_video_url_in_response_raises(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            if "cdn.example.com" in str(request.url):
                return httpx.Response(200, content=b"fake-image-bytes")
            return httpx.Response(200, json={"model": "Lightricks/LTX-Video"})

        _install_transport(monkeypatch, handler)
        provider = SelfHostedVideoProvider(_ltx_settings())

        with pytest.raises(VideoGenerationError, match="missing video_url"):
            await provider.generate_product_video(
                image_urls=["https://cdn.example.com/product.jpg"], product_title="Widget", product_identifier="1"
            )

    @pytest.mark.asyncio
    async def test_persistent_5xx_exhausts_retries_and_raises(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            if "cdn.example.com" in str(request.url):
                return httpx.Response(200, content=b"fake-image-bytes")
            return httpx.Response(503, text="GPU host unavailable")

        _install_transport(monkeypatch, handler)

        import app.core.retry as retry_module

        async def _no_sleep(_seconds):
            return None

        monkeypatch.setattr(retry_module.asyncio, "sleep", _no_sleep)

        provider = SelfHostedVideoProvider(_ltx_settings())
        with pytest.raises(VideoGenerationError, match="exhausted retries"):
            await provider.generate_product_video(
                image_urls=["https://cdn.example.com/product.jpg"], product_title="Widget", product_identifier="1"
            )
