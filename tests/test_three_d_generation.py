"""Tests app.integrations.three_d_generation: both providers.

SelfHostedThreeDProvider is tested via mocked httpx.AsyncClient
(httpx.MockTransport, same pattern as tests/test_shopify_admin.py) -- no
real network call, no real GPU host needed.

HuggingFaceSpaceThreeDProvider calls gradio_client.Client, a separate
library from httpx -- mocked by monkeypatching gradio_client.Client
itself with a fake that returns a real small local file, so the
"read the returned model_path's bytes" code path is genuinely exercised.
"""
from __future__ import annotations

import httpx
import pytest

from app.core.config import Settings
from app.integrations.three_d_generation import (
    GeneratedModel,
    HuggingFaceSpaceThreeDProvider,
    SelfHostedThreeDProvider,
    ThreeDGenerationError,
    get_three_d_provider,
)


def _settings(**overrides) -> Settings:
    defaults = dict(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost/db",
        REDIS_URL="redis://localhost:6379/0",
        THREE_D_GENERATION_ENABLED=True,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _sf3d_settings(**overrides) -> Settings:
    defaults = dict(
        THREE_D_PROVIDER="sf3d", THREE_D_API_BASE_URL="https://3d.example.com", THREE_D_API_KEY="secret-key"
    )
    defaults.update(overrides)
    return _settings(**defaults)


def _hf_settings(**overrides) -> Settings:
    defaults = dict(THREE_D_PROVIDER="huggingface", HUGGINGFACE_API_TOKEN="hf_test_token")
    defaults.update(overrides)
    return _settings(**defaults)


def _install_transport(monkeypatch, handler):
    import app.integrations.three_d_generation as module

    original_client = httpx.AsyncClient

    def _client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", _client_factory)


class TestGetThreeDProvider:
    def test_disabled_returns_none(self):
        assert get_three_d_provider(_settings(THREE_D_GENERATION_ENABLED=False)) is None

    def test_defaults_to_huggingface_provider_name(self):
        # No token configured -- factory returns None (not configured),
        # but the *default* provider choice itself is "huggingface".
        assert get_three_d_provider(_settings()) is None

    def test_huggingface_configured_returns_hf_space_provider(self):
        provider = get_three_d_provider(_hf_settings())
        assert isinstance(provider, HuggingFaceSpaceThreeDProvider)

    def test_huggingface_missing_token_returns_none(self):
        assert get_three_d_provider(_hf_settings(HUGGINGFACE_API_TOKEN=None)) is None

    def test_sf3d_missing_base_url_returns_none(self):
        assert get_three_d_provider(_sf3d_settings(THREE_D_API_BASE_URL=None)) is None

    def test_sf3d_missing_api_key_returns_none(self):
        assert get_three_d_provider(_sf3d_settings(THREE_D_API_KEY=None)) is None

    def test_sf3d_configured_returns_self_hosted_provider(self):
        provider = get_three_d_provider(_sf3d_settings())
        assert isinstance(provider, SelfHostedThreeDProvider)

    def test_unknown_provider_raises(self):
        with pytest.raises(ThreeDGenerationError, match="unknown THREE_D_PROVIDER"):
            get_three_d_provider(_settings(THREE_D_PROVIDER="meshy"))

    def test_unknown_model_raises_at_construction(self):
        with pytest.raises(ThreeDGenerationError, match="unknown THREE_D_MODEL"):
            SelfHostedThreeDProvider(_sf3d_settings(THREE_D_MODEL="meshy"))


class TestHuggingFaceSpaceThreeDProvider:
    def test_missing_token_raises_at_construction(self):
        with pytest.raises(ThreeDGenerationError, match="not configured"):
            HuggingFaceSpaceThreeDProvider(_hf_settings(HUGGINGFACE_API_TOKEN=None))

    @pytest.mark.asyncio
    async def test_generate_model_happy_path(self, monkeypatch, tmp_path):
        image_calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            image_calls.append(request)
            return httpx.Response(200, content=b"fake-image-bytes")

        _install_transport(monkeypatch, handler)

        # Real, small local file standing in for what gradio_client would
        # have downloaded -- the provider's job (reading it into bytes)
        # is exercised for real; only the network call to the Space
        # itself is faked.
        fake_model_path = tmp_path / "output.glb"
        fake_model_path.write_bytes(b"glTF-fake-binary-content")

        predict_calls = []

        class _FakeClient:
            def __init__(self, space_id, hf_token):
                predict_calls.append({"space_id": space_id, "hf_token": hf_token})

            def predict(self, image_file, foreground_ratio, remesh_option, vertex_count, texture_size, api_name):
                predict_calls.append(
                    {
                        "foreground_ratio": foreground_ratio,
                        "remesh_option": remesh_option,
                        "vertex_count": vertex_count,
                        "texture_size": texture_size,
                        "api_name": api_name,
                    }
                )
                return ("preview.png", str(fake_model_path))

        import gradio_client

        monkeypatch.setattr(gradio_client, "Client", _FakeClient)
        monkeypatch.setattr(gradio_client, "handle_file", lambda path: path)

        provider = HuggingFaceSpaceThreeDProvider(_hf_settings(THREE_D_QUALITY_PRESET="standard"))
        result = await provider.generate_model(image_url="https://cdn.example.com/product.jpg", product_identifier="42")

        assert isinstance(result, GeneratedModel)
        assert result.model_url is None
        assert result.model_bytes == b"glTF-fake-binary-content"

        assert predict_calls[0]["space_id"] == "stabilityai/stable-fast-3d"
        assert predict_calls[0]["hf_token"] == "hf_test_token"
        assert predict_calls[1]["remesh_option"] == "Triangle"  # standard preset, title-cased for the HF Space
        assert predict_calls[1]["vertex_count"] == 20_000
        assert predict_calls[1]["texture_size"] == 1024
        assert predict_calls[1]["api_name"] == "/run_button"

    @pytest.mark.asyncio
    async def test_source_image_fetch_failure_raises(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text="not found")

        _install_transport(monkeypatch, handler)
        provider = HuggingFaceSpaceThreeDProvider(_hf_settings())

        with pytest.raises(ThreeDGenerationError, match="could not fetch source image"):
            await provider.generate_model(image_url="https://cdn.example.com/missing.jpg", product_identifier="1")

    @pytest.mark.asyncio
    async def test_space_call_failure_raises_three_d_generation_error(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"fake-image-bytes")

        _install_transport(monkeypatch, handler)

        class _FailingClient:
            def __init__(self, space_id, hf_token):
                pass

            def predict(self, *args, **kwargs):
                raise RuntimeError("ZeroGPU quota exceeded")

        import gradio_client

        monkeypatch.setattr(gradio_client, "Client", _FailingClient)
        monkeypatch.setattr(gradio_client, "handle_file", lambda path: path)

        provider = HuggingFaceSpaceThreeDProvider(_hf_settings())
        with pytest.raises(ThreeDGenerationError, match="Hugging Face Space generation failed"):
            await provider.generate_model(image_url="https://cdn.example.com/product.jpg", product_identifier="1")

    def test_quality_preset_clamped_to_hf_space_texture_size_range(self):
        # "high" preset's texture_size (2048) is already within the HF
        # Space's real [512, 2048] Slider range -- this just confirms
        # the clamp doesn't corrupt an already-valid value.
        provider = HuggingFaceSpaceThreeDProvider(_hf_settings(THREE_D_QUALITY_PRESET="high"))
        assert provider._texture_size == 2048
        assert provider._remesh_option == "None"
        assert provider._vertex_count == -1


@pytest.mark.asyncio
async def test_generate_model_happy_path_sf3d(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if str(request.url) == "https://cdn.example.com/product.jpg":
            return httpx.Response(200, content=b"fake-image-bytes")
        assert str(request.url) == "https://3d.example.com/generate/sf3d"
        assert request.headers["X-API-Key"] == "secret-key"
        return httpx.Response(
            200, json={"glb_url": "https://3d.example.com/outputs/sf3d-abc.glb", "model": "sf3d", "generation_id": "abc"}
        )

    _install_transport(monkeypatch, handler)
    provider = SelfHostedThreeDProvider(_sf3d_settings(THREE_D_MODEL="sf3d", THREE_D_QUALITY_PRESET="standard"))

    result = await provider.generate_model(image_url="https://cdn.example.com/product.jpg", product_identifier="42")

    assert isinstance(result, GeneratedModel)
    assert result.model_url == "https://3d.example.com/outputs/sf3d-abc.glb"
    assert result.model_bytes is None
    assert len(calls) == 2
    post_request = calls[1]
    body = post_request.content.decode(errors="ignore")
    assert b"fake-image-bytes" in post_request.content
    assert "1024" in body  # bake_resolution
    assert "triangle" in body  # remesh_option
    assert "20000" in body  # vertex_count


@pytest.mark.asyncio
async def test_generate_model_trellis_sends_no_quality_form_fields(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if "cdn.example.com" in str(request.url):
            return httpx.Response(200, content=b"fake-image-bytes")
        assert str(request.url) == "https://3d.example.com/generate/trellis"
        assert b"bake_resolution" not in request.content
        return httpx.Response(200, json={"glb_url": "https://3d.example.com/outputs/trellis-abc.glb"})

    _install_transport(monkeypatch, handler)
    provider = SelfHostedThreeDProvider(_sf3d_settings(THREE_D_MODEL="trellis"))

    result = await provider.generate_model(image_url="https://cdn.example.com/product.jpg", product_identifier="42")
    assert result.model_url == "https://3d.example.com/outputs/trellis-abc.glb"


@pytest.mark.asyncio
async def test_source_image_fetch_failure_raises_three_d_generation_error(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="not found")

    _install_transport(monkeypatch, handler)
    provider = SelfHostedThreeDProvider(_sf3d_settings())

    with pytest.raises(ThreeDGenerationError, match="could not fetch source image"):
        await provider.generate_model(image_url="https://cdn.example.com/missing.jpg", product_identifier="1")


@pytest.mark.asyncio
async def test_missing_glb_url_in_response_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if "cdn.example.com" in str(request.url):
            return httpx.Response(200, content=b"fake-image-bytes")
        return httpx.Response(200, json={"model": "sf3d"})  # no glb_url

    _install_transport(monkeypatch, handler)
    provider = SelfHostedThreeDProvider(_sf3d_settings())

    with pytest.raises(ThreeDGenerationError, match="missing glb_url"):
        await provider.generate_model(image_url="https://cdn.example.com/product.jpg", product_identifier="1")


@pytest.mark.asyncio
async def test_persistent_5xx_exhausts_retries_and_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if "cdn.example.com" in str(request.url):
            return httpx.Response(200, content=b"fake-image-bytes")
        return httpx.Response(503, text="GPU host unavailable")

    _install_transport(monkeypatch, handler)

    import app.core.retry as retry_module

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _no_sleep)

    provider = SelfHostedThreeDProvider(_sf3d_settings())
    with pytest.raises(ThreeDGenerationError, match="exhausted retries"):
        await provider.generate_model(image_url="https://cdn.example.com/product.jpg", product_identifier="1")


@pytest.mark.asyncio
async def test_transient_5xx_then_success(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "cdn.example.com" in str(request.url):
            return httpx.Response(200, content=b"fake-image-bytes")
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, text="temporarily busy")
        return httpx.Response(200, json={"glb_url": "https://3d.example.com/outputs/sf3d-retry.glb"})

    _install_transport(monkeypatch, handler)

    import app.core.retry as retry_module

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _no_sleep)

    provider = SelfHostedThreeDProvider(_sf3d_settings())
    result = await provider.generate_model(image_url="https://cdn.example.com/product.jpg", product_identifier="1")
    assert result.model_url == "https://3d.example.com/outputs/sf3d-retry.glb"
    assert len(calls) == 2
