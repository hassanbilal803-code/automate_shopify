"""
User's explicit ask: replace placeholder/test product images with real,
professional-looking AI-generated photography, at zero cost -- confirmed
live this session that every real image/video model on the existing
Gemini account requires a paid tier (`limit: 0` on free tier for
`gemini-*-image` and `veo-*` models). Pollinations.ai is the real,
genuinely free alternative: no API key, no signup, no billing --
confirmed live (a real request returned a real 23KB JPEG).

Deliberately not a generate-then-upload flow: Pollinations' own URL
*is* a real, publicly fetchable image endpoint (a GET request that
returns image bytes directly, generated lazily on first fetch) -- so the
URL itself can be handed straight to Shopify's `productSet.files.
originalSource` (see app.integrations.shopify_admin), which fetches it
independently. No object storage, no staged upload, no bytes ever pass
through this app's own process.

`generate_image_urls` is async and actually fetches each URL once
itself before returning it ("pre-warms" it) -- real, live-caught finding
this session: Pollinations' free anonymous tier is rate-limited to
roughly one *generation* per ~15s, but once an exact URL has been
generated, Cloudflare's edge cache in front of it (`cache-control:
public, max-age=31536000, immutable`, confirmed live) serves that same
response instantly and repeatedly afterward. A previous version of this
provider just constructed URLs and handed them straight to Shopify
uncounted -- Shopify then fetched all of them at once, and only the
first ever completed before the rate limit kicked in on the rest,
producing real `status: FAILED` media entries (this session's own
earlier live testing). Pre-fetching sequentially, with real spacing
between *new* generations, means Shopify's own fetch always hits an
already-cached, already-real response.

Known tradeoff, not hidden: Pollinations is a free community service,
not a commercial SLA -- no uptime guarantee, and quality/consistency is
lower than a paid model like Gemini's own image generation would be.
`get_image_provider` is the one seam a future paid provider (once
billing is enabled) would replace this behind, without touching
callers.
"""
from __future__ import annotations

import asyncio
import logging
import urllib.parse
from abc import ABC, abstractmethod

import httpx

from app.core.config import Settings

logger = logging.getLogger("integrations.image_generation")

# User's explicit ask ("make it beautiful... professional big store as
# nike outfitters"): a premium, commercial-catalog styled prompt suffix,
# applied to every generated image so a product's photos look like they
# belong in the same real catalog, not a randomly different photographic
# style per image.
PROFESSIONAL_PRODUCT_PHOTO_STYLE = (
    "premium e-commerce product photography, professional studio lighting, "
    "clean minimal background, sharp focus, high-end commercial catalog quality, "
    "no text, no watermark, no logo"
)

# Real angle/framing variation per image, not just a different random
# seed of the identical shot -- this is what actually makes multiple
# generated photos look like a real multi-angle product gallery (a hero
# shot, a three-quarter angle, a close-up detail shot) instead of near-
# duplicates of the same framing. Cycled through by index when `count`
# exceeds the list length.
_SHOT_ANGLES = [
    "front-facing hero shot, product perfectly centered",
    "three-quarter angle view showing depth and real dimension",
    "close-up detail shot highlighting texture, material, and craftsmanship",
]

# Pollinations' free anonymous tier's own documented real-world rate
# limit for *new* generations -- see this module's own docstring for why
# pre-warming at this pace, then handing Shopify already-cached URLs,
# is what actually fixed the FAILED-media issue found live this session.
_GENERATION_SPACING_SECONDS = 15.0


class ImageGenerationError(Exception):
    """Non-retryable failure building/using an image generation source."""


class ImageGenerationProvider(ABC):
    @abstractmethod
    async def generate_image_urls(self, *, product_title: str, count: int) -> list[str]: ...


class PollinationsImageProvider(ImageGenerationProvider):
    """
    Real, free, no-key image generation (see module docstring). Builds
    `count` distinct-angle, distinct-seed URLs from the same styled
    prompt for real variation between images (not the same image
    repeated), pre-fetches each one in turn to actually generate and
    cache it, then hands back the now-warmed URLs for Shopify to fetch.
    """

    _BASE_URL = "https://image.pollinations.ai/prompt"

    def __init__(self) -> None:
        self._timeout = httpx.Timeout(90.0, connect=15.0)

    async def generate_image_urls(self, *, product_title: str, count: int) -> list[str]:
        if not product_title:
            raise ImageGenerationError("product_title is required to generate an image prompt")
        if count < 1:
            raise ImageGenerationError("count must be at least 1")

        urls = []
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            for seed in range(count):
                angle = _SHOT_ANGLES[seed % len(_SHOT_ANGLES)]
                prompt = f"{product_title}, {angle}, {PROFESSIONAL_PRODUCT_PHOTO_STYLE}"
                encoded_prompt = urllib.parse.quote(prompt)
                url = f"{self._BASE_URL}/{encoded_prompt}?width=1024&height=1024&nologo=true&model=flux&seed={seed}"

                if seed > 0:
                    await asyncio.sleep(_GENERATION_SPACING_SECONDS)

                try:
                    response = await client.get(url)
                    response.raise_for_status()
                    if not response.content:
                        logger.warning(
                            "PollinationsImageProvider: empty response pre-warming %s, skipping this image", url
                        )
                        continue
                except httpx.HTTPError as exc:
                    logger.warning("PollinationsImageProvider: could not pre-warm %s, skipping: %s", url, exc)
                    continue

                urls.append(url)

        if not urls:
            raise ImageGenerationError(f"could not generate any images for {product_title!r}")
        return urls


def get_image_provider(settings: Settings) -> ImageGenerationProvider | None:
    """
    The one place a caller asks "give me the configured image provider" --
    `None` when disabled, so callers fall back to whatever real images
    (if any) the product already has rather than crashing. Currently
    always Pollinations when enabled; a future paid provider (Gemini's
    own image models, once billing is enabled) is a new branch here, not
    a change to any caller.
    """
    if not settings.product_image_generation_enabled:
        return None
    return PollinationsImageProvider()
