"""
3D Model Generation Engine -- two providers behind one interface, same
split as app/integrations/video_generation.py:

- `HuggingFaceSpaceThreeDProvider` (default, `THREE_D_PROVIDER=huggingface`):
  calls Stability AI's own public Hugging Face Space
  (`stabilityai/stable-fast-3d`, real, live, confirmed via
  `huggingface.co/api/spaces/.../runtime` returning `stage: RUNNING` on
  real `zero-a10g` hardware) via `gradio_client`. Runs on Hugging Face's
  GPU, not the user's -- genuinely free (a personal access token from a
  free HF account unlocks 5 GPU-minutes/day; SF3D's own inference is
  well under a second per image, confirmed via services/image-to-3d-api's
  own docs, so that quota covers many real generations/day), no GPU
  purchase or rental needed. User's explicit ask ("go for 3d model also
  without gpus").
- `SelfHostedThreeDProvider` (`THREE_D_PROVIDER=sf3d`): calls the
  self-hosted `services/image-to-3d-api` microservice for when a real
  dedicated GPU host exists instead.

Both implement the same `ThreeDModelProvider` interface and return a
`GeneratedModel`, so `app/tasks/three_d_generation_tasks.py` and
`ShopifyPublisher.attach_model_3d` don't care which one ran -- same
`GeneratedVideo`/attach_product_video shape this session already
established for the Video Generation Engine.
"""
from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass

import httpx

from app.core.config import Settings
from app.core.retry import RetryableError, retry_with_backoff

logger = logging.getLogger("integrations.three_d_generation")

# Every model services/image-to-3d-api actually serves, keyed by
# Settings.three_d_model. Only relevant to SelfHostedThreeDProvider.
_MODEL_ENDPOINTS: dict[str, str] = {
    "sf3d": "/generate/sf3d",
    "trellis": "/generate/trellis",
    "hunyuan": "/generate/hunyuan",
}

# (bake_resolution/texture_size, remesh_option, vertex_count) -- shared
# by both providers (the HF Space's `/run_button` endpoint takes the
# same three real SF3D parameters -- `texture_size`, `remesh_option`
# ['None'/'Triangle'/'Quad'], `vertex_count` -- confirmed live via
# `gradio_client.Client(...).view_api()` against the real running Space
# this session). vertex_count=-1 means "let SF3D decide" (its own
# default) -- draft/standard target an explicit lower vertex count for
# faster web loading, at some cost to fidelity on complex shapes.
_QUALITY_PRESETS: dict[str, tuple[int, str, int]] = {
    "draft": (512, "triangle", 10_000),
    "standard": (1024, "triangle", 20_000),
    "high": (2048, "none", -1),
}
# HF Space's own /run_button remesh_option Radio uses title-case literals
# ('None'/'Triangle'/'Quad'), unlike services/image-to-3d-api's lowercase
# form fields -- confirmed via the same live view_api() introspection.
_HF_REMESH_OPTION_MAP = {"none": "None", "triangle": "Triangle", "quad": "Quad"}

HF_SPACE_TEXTURE_SIZE_MIN = 512
HF_SPACE_TEXTURE_SIZE_MAX = 2048


@dataclass(frozen=True)
class GeneratedModel:
    """
    Exactly one of `model_url` / `model_bytes` is set -- same shape as
    video_generation.py's GeneratedVideo. SelfHostedThreeDProvider
    returns a URL (the microservice's own output); HuggingFaceSpaceThreeDProvider
    returns raw bytes (gradio_client downloads the result to a local
    temp file, there's no URL of our own to hand Shopify).
    """

    model_url: str | None = None
    model_bytes: bytes | None = None


class ThreeDGenerationError(Exception):
    """Non-retryable failure generating or fetching a 3D model."""


class ThreeDModelProvider(ABC):
    @abstractmethod
    async def generate_model(self, *, image_url: str, product_identifier: str) -> GeneratedModel: ...


# --- HuggingFaceSpaceThreeDProvider: free, no GPU needed --------------------


class HuggingFaceSpaceThreeDProvider(ThreeDModelProvider):
    """
    Calls Stability AI's public `stabilityai/stable-fast-3d` Hugging
    Face Space over `gradio_client` -- real inference on Hugging Face's
    own ZeroGPU (`zero-a10g`) hardware, not anything self-hosted.

    Requires a free Hugging Face account's personal access token
    (`HUGGINGFACE_API_TOKEN`) -- live-confirmed this session that a
    fully anonymous (no token) call fails fast (~3s, before ever
    reaching the GPU): Hugging Face's ZeroGPU anonymous pool is a tiny
    shared 2-minutes/day quota, almost always exhausted by other users.
    A logged-in free account gets its own 5-minutes/day quota instead --
    SF3D's own inference is well under a second per image, so that's
    real headroom for many product generations/day, not a token-gated
    formality.
    """

    def __init__(self, settings: Settings):
        if not settings.huggingface_api_token:
            raise ThreeDGenerationError("HUGGINGFACE_API_TOKEN not configured")
        self._token = settings.huggingface_api_token
        self._space_id = settings.huggingface_three_d_space_id
        texture_size, remesh_option, vertex_count = _QUALITY_PRESETS.get(
            settings.three_d_quality_preset, _QUALITY_PRESETS["standard"]
        )
        self._texture_size = max(HF_SPACE_TEXTURE_SIZE_MIN, min(HF_SPACE_TEXTURE_SIZE_MAX, texture_size))
        self._remesh_option = _HF_REMESH_OPTION_MAP[remesh_option]
        self._vertex_count = vertex_count

    async def generate_model(self, *, image_url: str, product_identifier: str) -> GeneratedModel:
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0)) as client:
            try:
                image_response = await client.get(image_url)
                image_response.raise_for_status()
            except httpx.HTTPError as exc:
                raise ThreeDGenerationError(f"could not fetch source image {image_url}: {exc}") from exc

        # gradio_client is a synchronous library (its own internal
        # threadpool notwithstanding, the public .predict() call blocks)
        # -- run it in a worker thread so this doesn't block the event
        # loop for the full generation+queue duration, same reasoning as
        # SlideshowVideoProvider's asyncio.to_thread use.
        try:
            model_bytes = await asyncio.to_thread(
                self._call_space, image_response.content, product_identifier
            )
        except Exception as exc:
            raise ThreeDGenerationError(f"Hugging Face Space generation failed: {exc}") from exc

        return GeneratedModel(model_bytes=model_bytes)

    def _call_space(self, image_bytes: bytes, product_identifier: str) -> bytes:
        import tempfile
        from pathlib import Path

        from gradio_client import Client, handle_file

        with tempfile.TemporaryDirectory() as tmp_dir:
            image_path = Path(tmp_dir) / f"{product_identifier}.jpg"
            image_path.write_bytes(image_bytes)

            client = Client(self._space_id, hf_token=self._token)
            _preview, model_path = client.predict(
                handle_file(str(image_path)),
                0.85,
                self._remesh_option,
                self._vertex_count,
                self._texture_size,
                api_name="/run_button",
            )
            return Path(model_path).read_bytes()


# --- SelfHostedThreeDProvider: needs a real dedicated GPU host -------------


class SelfHostedThreeDProvider(ThreeDModelProvider):
    """
    Calls the self-hosted services/image-to-3d-api microservice (see that
    service's own README for deployment instructions).
    """

    def __init__(self, settings: Settings):
        if not settings.three_d_api_base_url or not settings.three_d_api_key:
            raise ThreeDGenerationError("THREE_D_API_BASE_URL / THREE_D_API_KEY not configured")
        if settings.three_d_model not in _MODEL_ENDPOINTS:
            raise ThreeDGenerationError(
                f"unknown THREE_D_MODEL {settings.three_d_model!r} -- must be one of {sorted(_MODEL_ENDPOINTS)}"
            )
        self._base_url = settings.three_d_api_base_url.rstrip("/")
        self._api_key = settings.three_d_api_key
        self._model = settings.three_d_model
        self._bake_resolution, self._remesh_option, self._vertex_count = _QUALITY_PRESETS.get(
            settings.three_d_quality_preset, _QUALITY_PRESETS["standard"]
        )
        # Generation on a single-GPU host is genuinely slow (TRELLIS/
        # Hunyuan3D-2.1 in particular can take well over a minute; even
        # fast SF3D may be queued behind another request on that
        # service's own single asyncio.Lock) -- a short HTTP timeout
        # here would misclassify "still generating" as a failure.
        self._timeout = httpx.Timeout(300.0, connect=15.0)

    async def generate_model(self, *, image_url: str, product_identifier: str) -> GeneratedModel:
        endpoint = _MODEL_ENDPOINTS[self._model]

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                image_response = await client.get(image_url)
                image_response.raise_for_status()
            except httpx.HTTPError as exc:
                raise ThreeDGenerationError(f"could not fetch source image {image_url}: {exc}") from exc

            form_data = {}
            if self._model == "sf3d":
                form_data = {
                    "bake_resolution": str(self._bake_resolution),
                    "remesh_option": self._remesh_option,
                    "vertex_count": str(self._vertex_count),
                }

            async def _attempt() -> dict:
                try:
                    response = await client.post(
                        f"{self._base_url}{endpoint}",
                        headers={"X-API-Key": self._api_key},
                        files={"image": (f"{product_identifier}.jpg", image_response.content, "image/jpeg")},
                        data=form_data,
                    )
                except httpx.ConnectError as exc:
                    raise RetryableError(f"connection error: {exc}") from exc
                except httpx.TimeoutException as exc:
                    raise RetryableError(f"timeout: {exc}") from exc

                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    raise RetryableError(
                        "rate limited", retry_after_seconds=float(retry_after) if retry_after else None
                    )
                if response.status_code >= 500:
                    raise RetryableError(f"3D generation service error: {response.status_code}")
                if response.status_code >= 400:
                    raise ThreeDGenerationError(
                        f"3D generation request error {response.status_code}: {response.text}"
                    )
                return response.json()

            try:
                body = await retry_with_backoff(_attempt, max_attempts=3, operation_name="three_d_generation")
            except RetryableError as exc:
                raise ThreeDGenerationError(f"exhausted retries: {exc}") from exc

        glb_url = body.get("glb_url")
        if not glb_url:
            raise ThreeDGenerationError(f"3D generation service response missing glb_url: {body}")
        return GeneratedModel(model_url=glb_url)


_PROVIDER_NAMES = {"huggingface", "sf3d"}


def get_three_d_provider(settings: Settings) -> ThreeDModelProvider | None:
    """
    The one place a caller asks "give me the configured 3D provider" --
    `None` when disabled or not configured, so callers skip 3D generation
    entirely rather than crashing. "huggingface" (the default) needs only
    a free HUGGINGFACE_API_TOKEN, no GPU host of your own; "sf3d" keeps
    the old self-hosted-GPU behavior for when one exists.
    """
    if not settings.three_d_generation_enabled:
        return None
    if settings.three_d_provider not in _PROVIDER_NAMES:
        raise ThreeDGenerationError(
            f"unknown THREE_D_PROVIDER {settings.three_d_provider!r} -- must be one of {sorted(_PROVIDER_NAMES)}"
        )
    if settings.three_d_provider == "huggingface":
        if not settings.huggingface_api_token:
            return None
        return HuggingFaceSpaceThreeDProvider(settings)
    if not settings.three_d_api_base_url or not settings.three_d_api_key:
        return None
    return SelfHostedThreeDProvider(settings)
