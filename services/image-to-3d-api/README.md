# Image-to-3D Generation API

Self-hosted alternative to Meshy's paid API -- serves `microsoft/TRELLIS-image-large`,
`tencent/Hunyuan3D-2.1`, and `stabilityai/stable-fast-3d` (SF3D) behind three
REST endpoints, for a single GPU host deployed via Coolify.

**SF3D is the recommended default** for the main shopify-automation app's
automatic per-product 3D model generation
(`app/integrations/three_d_generation.py`) -- a single feed-forward pass
(real-world generation time on the order of seconds, not minutes), no
separate multi-stage texture bake, and meaningfully lower VRAM than
TRELLIS/Hunyuan3D-2.1. Lower peak fidelity than either on a hard case,
but the right tradeoff for "every newly published product gets a model,
unattended" rather than a curated one-off asset. TRELLIS/Hunyuan3D-2.1
stay available on this same service for anyone who wants their higher
(slower, heavier) fidelity instead.

**Licensing -- read before commercial use**: SF3D ships under the
Stability AI Community License: free for organizations with under $1M in
annual revenue, a paid Stability AI Enterprise license required above
that. This is a real condition on the model weights, not a note about
this codebase -- confirm which bracket applies to your store.

## Honest status of this file set

Written against the real, public APIs of both projects, but **not executed
against a real GPU** -- there is no CUDA hardware available in the environment
this was written in. Expect real iteration on the first Coolify build,
especially around the pinned dependency versions in the Dockerfile
(`flash-attn`, `spconv-cu120`, `kaolin`, `nvdiffrast`) -- these are
genuinely CUDA/torch-version-sensitive across both upstream projects, which
is exactly why the Dockerfile pins versions explicitly and explains its
reasoning inline rather than leaving them to `pip`'s own resolution.

This is not free to run: a real GPU-backed cloud instance costs real
money, charged by the hour (or per-minute on serverless GPU platforms) --
it trades Meshy's flat $20/month for a cost that scales with actual usage
and uptime, which can be cheaper or more expensive depending on how much
you generate and whether the host stays running idle between requests.

## Endpoints

- `POST /generate/sf3d` -- multipart `image` file, optional form fields
  `bake_resolution` (default `1024`), `remesh_option` (`none` /
  `triangle` / `quad`, default `triangle`), `vertex_count` (default `-1`,
  meaning SF3D's own default) -> `{"glb_url", "model", "generation_id"}`
- `POST /generate/trellis` -- multipart `image` file -> same response shape
- `POST /generate/hunyuan` -- same shape, routes through Hunyuan3D-2.1's
  two-stage shape + PBR texture pipeline instead
- `GET /health` -- reports whether CUDA is actually available in the
  running container

Both generation endpoints require `X-API-Key: <IMAGE_TO_3D_API_KEY>` --
this is a real GPU-metered endpoint; do not deploy it without auth reachable
from the internet.

## Required environment variables (set these in Coolify)

| Variable | Required | Purpose |
|---|---|---|
| `IMAGE_TO_3D_API_KEY` | yes | Shared secret for the `X-API-Key` header. App refuses to start without it. |
| `PUBLIC_BASE_URL` | yes | The URL this service is actually reachable at once deployed -- used to build the `glb_url` returned to callers (e.g. Shopify needs a real fetchable URL). |
| `OUTPUT_DIR` | no (default `/data/outputs`) | Where generated `.glb` files are written. Mount a persistent Coolify volume here, or files vanish on redeploy. |
| `MAX_IMAGE_DIMENSION` | no (default `1536`) | Downscale cap for oversized supplier photos before either model sees them. |
| `TRELLIS_MODEL_ID` / `HUNYUAN_MODEL_ID` / `SF3D_MODEL_ID` | no | Override the Hugging Face model ids if you pin a specific revision later. |

Also mount a persistent volume at `/data/huggingface-cache` (`HF_HOME`) --
without one, every container restart re-downloads tens of GB of model
weights from Hugging Face before it can serve a single request.

## GPU sizing

TRELLIS-image-large and Hunyuan3D-2.1's shape+paint stages have each been
reported to need on the order of 16-24GB VRAM depending on settings -- an
RTX 4090 (24GB) or an A10/A100-class cloud GPU is the realistic minimum
for either, not a smaller consumer card. SF3D is meaningfully lighter --
reported to run comfortably within ~6GB VRAM -- which is the other real
reason it's the recommended default for unattended per-product
generation: it fits on a smaller, cheaper GPU than either alternative.
This file's own VRAM-management strategy (serialize every request
through one lock; fully unload each pipeline after use) is what makes a
single GPU viable at all across three different models sharing one
host -- it does not make a genuinely undersized GPU work.

## Retention

Generated `.glb` files are written to disk and never deleted by this
service. If `OUTPUT_DIR` is a Coolify volume with no size limit, this
will grow unbounded -- add a real retention/cleanup job (a cron deleting
files older than N days, mirroring the pattern the main shopify-automation
app already uses for WhatsApp transcripts and order PII) before running
this in real production, not left as a future surprise.

## Calling this from the main shopify-automation pipeline

Now wired in: `app/integrations/three_d_generation.py` calls
`POST /generate/sf3d` on this service (configurable to `/trellis` or
`/hunyuan` via `THREE_D_MODEL`), and
`app/tasks/three_d_generation_tasks.py` runs that asynchronously after a
product publishes, then attaches the result to the Shopify product via
`ShopifyPublisher.attach_model_3d`. See that main app's own docs for the
full flow.

One correction to what this file said in an earlier version: `productSet`
is **not** safe to call again with only a new `files` entry to add a 3D
model to an *already-published* product with existing images.
`productSet`'s own docs (confirmed via live schema introspection) state
that for list fields (`files` included), any existing entry not
re-included in the call is deleted -- calling it with just the new
MODEL_3D file would silently wipe the product's existing photos.
`attach_model_3d` handles this correctly (queries the product's current
media, re-references each by `id`, and only then adds the new file) --
if you're calling `productSet` yourself for a similar purpose, do the
same, or use `fileCreate` for anything that doesn't need to stay
attached to a specific product.
