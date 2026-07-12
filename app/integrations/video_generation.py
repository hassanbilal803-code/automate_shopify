"""
Video Generation Engine -- two providers behind one interface:

- `SlideshowVideoProvider` (default, `VIDEO_PROVIDER=slideshow`): a
  simple image-1 -> image-2 -> image-3 Ken-Burns-zoom slideshow with
  crossfade transitions and a product-title text overlay, built with
  MoviePy entirely in-process. CPU-only -- no CUDA, no GPU host, no API
  key/base URL to configure. User's explicit ask, for testing/basic ads
  before a real GPU host exists for the AI model below.
- `SelfHostedVideoProvider` (`VIDEO_PROVIDER=ltx`): calls the self-hosted
  `services/video-generation-api` microservice (Lightricks/LTX-Video)
  for an actual AI-animated product clip. Needs a real deployed GPU host
  -- see that service's README.

Both implement the same `VideoGenerationProvider` interface and return a
`GeneratedVideo`, so `app/tasks/video_generation_tasks.py` and
`ShopifyPublisher.attach_product_video` don't care which one ran.
"""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.core.config import Settings
from app.core.retry import RetryableError, retry_with_backoff

logger = logging.getLogger("integrations.video_generation")

PRODUCT_VIDEO_PROMPT_STYLE = (
    "professional e-commerce product showcase video, slow smooth camera "
    "orbit around the product, clean studio lighting, no text, no watermark, no people"
)
DEFAULT_NEGATIVE_PROMPT = "worst quality, inconsistent motion, blurry, jittery, distorted, extra limbs"

# (width, height, num_frames, fps, num_inference_steps) -- only used by
# SelfHostedVideoProvider (LTX-Video). See that class for details.
_QUALITY_PRESETS: dict[str, tuple[int, int, int, int, int]] = {
    "draft": (512, 288, 81, 24, 25),
    "standard": (704, 480, 121, 24, 50),
    "high": (704, 480, 161, 24, 50),
}


@dataclass(frozen=True)
class GeneratedVideo:
    """
    Exactly one of `video_url` / `video_bytes` is set. A provider that
    generates a video on a remote host (SelfHostedVideoProvider) returns
    a URL Shopify can fetch itself; a provider that generates a video
    in-process (SlideshowVideoProvider) returns raw bytes, since there's
    no separate host serving them at a URL -- see
    ShopifyPublisher.attach_product_video for how each is actually
    attached (a plain `originalSource` URL vs. Shopify's staged-upload
    flow).
    """

    video_url: str | None = None
    video_bytes: bytes | None = None
    content_type: str = "video/mp4"


class VideoGenerationError(Exception):
    """Non-retryable failure generating or fetching a product video."""


class VideoGenerationProvider(ABC):
    @abstractmethod
    async def generate_product_video(
        self, *, image_urls: list[str], product_title: str, product_identifier: str
    ) -> GeneratedVideo: ...


# --- SlideshowVideoProvider: zero-GPU default -------------------------------

# Real, live-verified this session: MoviePy 2.x's `TextClip(font=None,
# ...)` delegates to Pillow's `ImageFont.load_default`, whose exact
# rendering behavior turned out to vary across Pillow/moviepy patch
# combinations (it rendered correctly under one resolved dependency set
# and raised under another, pinned, set) -- not something to depend on.
# A real, discoverable font file is used instead, for deterministic
# behavior regardless of exactly which compatible Pillow patch a given
# environment resolves.
_CANDIDATE_FONT_PATHS = [
    # Debian/Ubuntu (the realistic Coolify/production deploy target)
    # with `fonts-dejavu-core` (or `fonts-liberation`) installed.
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    # macOS, for local dev -- ships with these by default, no extra install.
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
]

# Square canvas, matching Pollinations' own default generated-image shape
# (app/integrations/image_generation.py) so a slideshow built from a mix
# of generated and supplier photos doesn't look inconsistently letterboxed.
SLIDESHOW_CANVAS_SIZE = 1024
SLIDESHOW_CROSSFADE_SECONDS = 0.6
# Ken Burns push-in: total zoom over one image's full on-screen duration
# (e.g. 0.15 == the image grows 15% by the time it's replaced/faded out).
# A deliberately subtle default -- a strong zoom on a short per-image
# window reads as jumpy, not cinematic.
SLIDESHOW_ZOOM_RATE = 0.15
SLIDESHOW_FPS = 24


def _resolve_font_path(override: str | None) -> str | None:
    if override:
        return override if os.path.isfile(override) else None
    for path in _CANDIDATE_FONT_PATHS:
        if os.path.isfile(path):
            return path
    return None


class SlideshowVideoProvider(VideoGenerationProvider):
    """
    Image 1 -> Image 2 -> Image 3, each with a Ken Burns zoom, crossfade
    transitions between them, product-title text overlay, exported as an
    N-second MP4 (default 10s) -- exactly the shape specified by the
    user. Real, live-verified this session: rendered and visually
    inspected actual output (not just imported/assumed to work),
    including the duration math needed to make the *actual* output
    length match `total_duration` despite crossfade overlap shortening a
    naive per-image-duration sum (`concatenate_videoclips(...,
    padding=-fade)` trims `fade` seconds per transition).
    """

    def __init__(self, settings: Settings):
        self._total_duration = settings.video_slideshow_duration_seconds
        self._max_images = settings.video_slideshow_max_images
        self._font_path = _resolve_font_path(settings.video_slideshow_font_path)
        if self._font_path is None:
            logger.warning(
                "SlideshowVideoProvider: no font file found (checked %s, and "
                "VIDEO_SLIDESHOW_FONT_PATH is not set) -- text overlay will be "
                "skipped for every video until one is available. Install "
                "fonts-dejavu-core (Debian/Ubuntu) or set VIDEO_SLIDESHOW_FONT_PATH.",
                _CANDIDATE_FONT_PATHS,
            )
        self._timeout = httpx.Timeout(30.0, connect=10.0)

    async def generate_product_video(
        self, *, image_urls: list[str], product_title: str, product_identifier: str
    ) -> GeneratedVideo:
        if not image_urls:
            raise VideoGenerationError("at least one image is required to build a slideshow")

        selected_urls = image_urls[: self._max_images]
        image_bytes_list = await self._fetch_images(selected_urls)
        if not image_bytes_list:
            raise VideoGenerationError(f"could not fetch any of the given source images: {selected_urls}")

        video_bytes = await asyncio.to_thread(self._render_slideshow, image_bytes_list, product_title)
        return GeneratedVideo(video_bytes=video_bytes)

    async def _fetch_images(self, urls: list[str]) -> list[bytes]:
        results = []
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            for url in urls:
                try:
                    response = await client.get(url)
                    response.raise_for_status()
                    results.append(response.content)
                except httpx.HTTPError as exc:
                    # Best-effort: one bad supplier image URL shouldn't sink
                    # the whole slideshow if the others are fine.
                    logger.warning("SlideshowVideoProvider: could not fetch %s, skipping: %s", url, exc)
        return results

    def _render_slideshow(self, image_bytes_list: list[bytes], product_title: str) -> bytes:
        """
        Synchronous, CPU-bound -- always called via `asyncio.to_thread`
        from `generate_product_video`, never directly, so it doesn't
        block the event loop.
        """
        from moviepy import CompositeVideoClip, ImageClip, TextClip, concatenate_videoclips
        from moviepy.video.fx import CrossFadeIn, CrossFadeOut

        n = len(image_bytes_list)
        fade = SLIDESHOW_CROSSFADE_SECONDS if n > 1 else 0.0
        per_image_duration = (self._total_duration + fade * (n - 1)) / n if n > 1 else self._total_duration
        size = SLIDESHOW_CANVAS_SIZE

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_dir_path = Path(tmp_dir)
            image_paths = []
            for i, content in enumerate(image_bytes_list):
                image_path = tmp_dir_path / f"src-{i}.jpg"
                image_path.write_bytes(content)
                image_paths.append(str(image_path))

            clips = []
            for i, image_path in enumerate(image_paths):
                base = ImageClip(image_path).resized(height=size)
                # `_per` defaults the closure's `per_image_duration` at
                # definition time -- without it every clip's zoom would
                # read whatever `per_image_duration` is by the time the
                # lambda actually runs (it's the same value here since
                # duration is uniform across images, but binding it
                # explicitly avoids a real, common late-binding-closure
                # bug if per-image durations ever become non-uniform).
                zoomed = base.resized(lambda t, _per=per_image_duration: 1 + SLIDESHOW_ZOOM_RATE * (t / _per))
                zoomed = zoomed.with_position("center").with_duration(per_image_duration)
                framed = CompositeVideoClip([zoomed], size=(size, size)).with_duration(per_image_duration)
                if n > 1:
                    if i > 0:
                        framed = framed.with_effects([CrossFadeIn(fade)])
                    if i < n - 1:
                        framed = framed.with_effects([CrossFadeOut(fade)])
                clips.append(framed)

            video = clips[0] if n == 1 else concatenate_videoclips(clips, method="compose", padding=-fade)

            if self._font_path and product_title:
                text = TextClip(
                    font=self._font_path,
                    text=product_title.upper(),
                    font_size=int(size * 0.06),
                    color="white",
                    stroke_color="black",
                    stroke_width=2,
                    size=(int(size * 0.9), None),
                    method="caption",
                )
                text = text.with_duration(video.duration).with_position(("center", size - int(size * 0.16)))
                video = CompositeVideoClip([video, text], size=(size, size))

            output_path = tmp_dir_path / "slideshow.mp4"
            video.write_videofile(str(output_path), fps=SLIDESHOW_FPS, codec="libx264", audio=False, logger=None)
            return output_path.read_bytes()


# --- SelfHostedVideoProvider: LTX-Video, needs a real GPU host -------------


class SelfHostedVideoProvider(VideoGenerationProvider):
    """
    Calls the self-hosted services/video-generation-api microservice's
    `/generate/video/image-to-video` endpoint (see that service's own
    README for deployment instructions) -- always image-to-video, never
    text-to-video: only an image-anchored clip can guarantee the actual
    product appears in frame, which is the entire point of a product-ad
    video.
    """

    def __init__(self, settings: Settings):
        if not settings.video_api_base_url or not settings.video_api_key:
            raise VideoGenerationError("VIDEO_API_BASE_URL / VIDEO_API_KEY not configured")
        self._base_url = settings.video_api_base_url.rstrip("/")
        self._api_key = settings.video_api_key
        self._width, self._height, self._num_frames, self._fps, self._num_inference_steps = _QUALITY_PRESETS.get(
            settings.video_quality_preset, _QUALITY_PRESETS["standard"]
        )
        # Video generation is genuinely slower than SF3D and can be
        # slower than TRELLIS/Hunyuan3D-2.1 too (50 inference steps over
        # 121+ frames on a single GPU) -- a short HTTP timeout here
        # would misclassify "still generating" as a failure.
        self._timeout = httpx.Timeout(600.0, connect=15.0)

    async def generate_product_video(
        self, *, image_urls: list[str], product_title: str, product_identifier: str
    ) -> GeneratedVideo:
        if not image_urls:
            raise VideoGenerationError("at least one image is required")
        image_url = image_urls[0]
        prompt = f"{product_title}, {PRODUCT_VIDEO_PROMPT_STYLE}" if product_title else PRODUCT_VIDEO_PROMPT_STYLE

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            try:
                image_response = await client.get(image_url)
                image_response.raise_for_status()
            except httpx.HTTPError as exc:
                raise VideoGenerationError(f"could not fetch source image {image_url}: {exc}") from exc

            form_data = {
                "prompt": prompt,
                "negative_prompt": DEFAULT_NEGATIVE_PROMPT,
                "width": str(self._width),
                "height": str(self._height),
                "num_frames": str(self._num_frames),
                "fps": str(self._fps),
                "num_inference_steps": str(self._num_inference_steps),
            }

            async def _attempt() -> dict:
                try:
                    response = await client.post(
                        f"{self._base_url}/generate/video/image-to-video",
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
                    raise RetryableError(f"video generation service error: {response.status_code}")
                if response.status_code >= 400:
                    raise VideoGenerationError(
                        f"video generation request error {response.status_code}: {response.text}"
                    )
                return response.json()

            try:
                body = await retry_with_backoff(_attempt, max_attempts=3, operation_name="video_generation")
            except RetryableError as exc:
                raise VideoGenerationError(f"exhausted retries: {exc}") from exc

        video_url = body.get("video_url")
        if not video_url:
            raise VideoGenerationError(f"video generation service response missing video_url: {body}")
        return GeneratedVideo(video_url=video_url)


_PROVIDER_NAMES = {"slideshow", "ltx"}


def get_video_provider(settings: Settings) -> VideoGenerationProvider | None:
    """
    The one place a caller asks "give me the configured video provider" --
    `None` when disabled, so callers skip video generation entirely
    rather than crashing. Unlike get_three_d_provider, "slideshow" (the
    default) needs no external base URL/key at all -- it's fully
    self-contained, so a fresh install genuinely generates real videos
    with zero additional configuration, no GPU host required. "ltx"
    keeps the old self-hosted-GPU behavior for when one exists.
    """
    if not settings.video_generation_enabled:
        return None
    if settings.video_provider not in _PROVIDER_NAMES:
        raise VideoGenerationError(f"unknown VIDEO_PROVIDER {settings.video_provider!r} -- must be one of {sorted(_PROVIDER_NAMES)}")
    if settings.video_provider == "slideshow":
        return SlideshowVideoProvider(settings)
    if not settings.video_api_base_url or not settings.video_api_key:
        return None
    return SelfHostedVideoProvider(settings)
