# Video Generation API (LTX-Video)

Self-hosted, free-to-run (beyond GPU rental) video generation -- serves
`Lightricks/LTX-Video` via diffusers' `LTXPipeline` (text-to-video) and
`LTXImageToVideoPipeline` (image-to-video), for a single GPU host
deployed via Coolify. Sibling service to `../image-to-3d-api` -- same
shape, same conventions, deliberately consistent.

## Honest status of this file set

Written against diffusers' real, current, documented LTX-Video API
(confirmed live this session, including the real default
`width=704, height=480, num_frames=161` and the real "divisible by 32"
dimension constraint) -- but **not executed against a real GPU** in this
environment. Lower risk than the sibling 3D service in one specific way:
LTX-Video is pure diffusers/transformers with no custom CUDA kernel
compilation step, so there's less that can go wrong on first build --
but the ~10-30GB of model weights and the actual generation quality/speed
still need a real GPU run to confirm.

## Endpoints

- `POST /generate/video/image-to-video` -- multipart `image` + form
  fields (`prompt`, `negative_prompt`, `width`, `height`, `num_frames`,
  `num_inference_steps`, `fps`) -> `{"video_url", ...}`. **This is the
  primary endpoint for the actual use case** -- animating a real or
  AI-generated product photo into a short product-ad clip. Text-to-video
  has no way to guarantee the actual product appears in frame.
- `POST /generate/video/text-to-video` -- same form fields, no image.
  Real, separate use case: a UGC-style intro/outro clip with no specific
  product photo involved.
- `GET /health`

Both generation endpoints require `X-API-Key: <VIDEO_GENERATION_API_KEY>`.

## Required environment variables

| Variable | Required | Purpose |
|---|---|---|
| `VIDEO_GENERATION_API_KEY` | yes | Shared secret for `X-API-Key`. App refuses to start without it. |
| `PUBLIC_BASE_URL` | yes | Where this service is actually reachable once deployed -- used to build the returned `video_url`. |
| `LTX_MODEL_ID` | no (default `Lightricks/LTX-Video`) | Swap to a distilled variant (e.g. `Lightricks/LTX-Video-0.9.7-distilled`) later for faster/cheaper generation once you've validated quality on the base model -- a config change, not a code change. |
| `OUTPUT_DIR` | no (default `/data/outputs`) | Mount a persistent Coolify volume here or generated clips vanish on redeploy. |
| `DEFAULT_WIDTH` / `DEFAULT_HEIGHT` / `DEFAULT_NUM_FRAMES` / `DEFAULT_FPS` / `DEFAULT_NUM_INFERENCE_STEPS` | no | Per-request overridable defaults. Width/height must both stay divisible by 32 -- the API rejects a request otherwise, doesn't silently round. |

Mount a persistent volume at `/data/huggingface-cache` (`HF_HOME`) too --
same reasoning as the 3D service.

## GPU sizing

The base LTX-Video checkpoint needs **~10GB VRAM** (real figure, from
diffusers' own docs) -- meaningfully lighter than TRELLIS/Hunyuan3D-2.1.
A single mid-range cloud GPU (e.g. an RTX 4090 or A10) has real headroom
here, unlike the 3D service where that's closer to the realistic floor.

## Can this run on the *same* GPU host as image-to-3d-api?

Only if you point both services' code at a shared lock (they don't share
one today -- each service has its own independent `asyncio.Lock`, scoped
to its own process). Running both services on one GPU without a shared
lock risks both trying to hold the GPU at once. Simplest safe setup:
deploy them as two separate Coolify services on two separate GPU
instances, or put a real request queue in front of both if you want to
share one GPU -- not something to silently assume is safe.

## Calling this from the main shopify-automation pipeline

Wired in, but **not the default anymore**: `app/integrations/
video_generation.py` has two providers behind one interface --
`SlideshowVideoProvider` (a zero-GPU MoviePy image slideshow, no
external service needed) is now the default (`VIDEO_PROVIDER=slideshow`,
the out-of-the-box setting), added once it became clear a real GPU host
for *this* service wasn't available yet. This service's
`SelfHostedVideoProvider` remains fully wired and correct -- switch to
it with `VIDEO_PROVIDER=ltx` once a real GPU host exists, no code
changes needed, just that one setting plus `VIDEO_API_BASE_URL`/
`VIDEO_API_KEY`.

When active, `SelfHostedVideoProvider` calls
`POST /generate/video/image-to-video` on this service with the product's
best available photo, and `app/tasks/video_generation_tasks.py` runs
that asynchronously right after a product publishes (alongside, not
instead of, the 3D-model generation task), then attaches the result to
the Shopify product via `ShopifyPublisher.attach_product_video` using
`contentType: "VIDEO"` (confirmed via live schema introspection this
session) -- not `"EXTERNAL_VIDEO"`, which is for YouTube/Vimeo links
specifically, not a URL this app's own service hosts. See the main app's
`app/tasks/three_d_generation_tasks.py` and `app/integrations/
shopify_admin.py::attach_model_3d`'s own docs for the "don't call
productSet with only the new file" landmine this attach logic (shared
via `_attach_file_preserving_existing_media`) was built to avoid.
