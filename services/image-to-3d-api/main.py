"""
Image-to-3D generation API -- serves microsoft/TRELLIS-image-large,
tencent/Hunyuan3D-2.1, and stabilityai/stable-fast-3d (SF3D) behind three
REST endpoints, for a single-GPU cloud host deployed via Coolify.

SF3D (`/generate/sf3d`) is the recommended default for the main
shopify-automation app's automatic per-product 3D generation (see
app/integrations/three_d_generation.py there): a single feed-forward
pass, no separate multi-stage texture bake, real-world generation time
on the order of half a second to a few seconds on a single consumer GPU
-- versus TRELLIS/Hunyuan3D-2.1's tens-of-seconds-to-minutes multi-stage
pipelines. Lower fidelity than either of those on a hard case, but a much
better fit for "every newly published product gets a model automatically,
unattended" than a slower, heavier model. TRELLIS and Hunyuan3D-2.1
remain available on this same service for anyone who wants their higher
(but slower/costlier) fidelity for a specific catalog.

Licensing, read before using this commercially: SF3D ships under the
Stability AI Community License -- free for organizations with under $1M
in annual revenue, otherwise a paid Stability AI Enterprise license is
required. This is a real legal condition on the model weights
themselves, not a note about this codebase -- confirm which bracket your
store falls into before relying on SF3D commercially.

IMPORTANT, read before deploying: this file was written against the real,
public APIs of both projects (TrellisImageTo3DPipeline / SLAT
representation for TRELLIS; the Hunyuan3DDiTFlowMatchingPipeline shape
stage + Hunyuan3DPaintPipeline PBR texture stage for Hunyuan3D-2.1), not
guessed -- but it has NOT been executed against a real GPU in this
environment (no CUDA hardware available here). Both upstream repos pin
exact CUDA/PyTorch/Python version combinations and compile custom CUDA
extensions (flash-attn, spconv, kaolin, nvdiffrast) that are genuinely
fragile across environments -- expect the FIRST real build on your actual
GPU host to need real iteration, not a guaranteed first-try success. This
is exactly why the Dockerfile pins a `-devel` CUDA image and installs
build tooling explicitly, per your own spec.

VRAM strategy (the actual reason this file is structured the way it is):
a single cloud GPU cannot hold TRELLIS + both Hunyuan3D-2.1 stages
resident at once without real risk of OOM. So:
  1. A process-wide asyncio.Lock serializes every generation request --
     this host runs ONE model on the GPU at a time, full stop. A second
     request queues behind the first rather than both trying to load
     onto the same device simultaneously.
  2. Each pipeline is constructed fresh, moved to `cuda`, run once, then
     explicitly deleted, followed by `torch.cuda.empty_cache()` and
     `gc.collect()` -- so nothing sits resident on the GPU between
     requests. This trades some latency (every request re-loads model
     weights) for the one thing that actually matters on a single GPU:
     never OOMing. If your GPU has enough VRAM headroom to keep a model
     warm and you'd rather optimize latency over memory safety, that's a
     deliberate tradeoff to make later, not the default here.
  3. Hunyuan3D-2.1's two stages (shape, then PBR texture) are ALSO loaded
     and unloaded sequentially within one request, not held together --
     the shape pipeline is fully released before the paint pipeline is
     constructed.
"""
from __future__ import annotations

import gc
import logging
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import torch
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile, status
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("image_to_3d_api")

# --- Config, all from env vars -- never hardcoded, same discipline as
# every credential in the main shopify-automation app this service feeds. ---
API_KEY = os.environ.get("IMAGE_TO_3D_API_KEY")
if not API_KEY:
    # Fail loudly at startup, not silently accept unauthenticated requests
    # to a GPU-metered endpoint reachable from the internet once deployed.
    raise RuntimeError("IMAGE_TO_3D_API_KEY must be set -- refusing to start an unauthenticated GPU endpoint")

OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "/data/outputs"))
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
# The base URL this service is publicly reachable at, e.g.
# https://your-service.example.com -- used to build the glb_url this API
# returns, which Shopify (or whatever calls this) fetches directly. Must
# match wherever Coolify actually exposes this service.
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
MAX_IMAGE_DIMENSION = int(os.environ.get("MAX_IMAGE_DIMENSION", "1536"))
TRELLIS_MODEL_ID = os.environ.get("TRELLIS_MODEL_ID", "microsoft/TRELLIS-image-large")
HUNYUAN_MODEL_ID = os.environ.get("HUNYUAN_MODEL_ID", "tencent/Hunyuan3D-2.1")
SF3D_MODEL_ID = os.environ.get("SF3D_MODEL_ID", "stabilityai/stable-fast-3d")
FILE_RETENTION_ON_DISK = True  # Coolify volume-backed; nothing deletes these automatically -- see README note.

# One generation on the GPU at a time -- see module docstring's VRAM
# strategy section for why this isn't optional on a single-GPU host.
_gpu_lock = None  # created inside the FastAPI lifespan, needs a running event loop


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _gpu_lock
    import asyncio

    _gpu_lock = asyncio.Lock()
    logger.info("image-to-3d-api starting up. CUDA available: %s", torch.cuda.is_available())
    if not torch.cuda.is_available():
        logger.warning(
            "CUDA is NOT available in this process -- both endpoints will fail at inference time. "
            "This is expected if you're smoke-testing the API shape without a GPU attached; it is "
            "not expected on the real deployed Coolify host."
        )
    yield
    logger.info("image-to-3d-api shutting down.")


app = FastAPI(title="Image-to-3D Generation API", version="1.0.0", lifespan=lifespan)
app.mount("/outputs", StaticFiles(directory=str(OUTPUT_DIR)), name="outputs")


def require_api_key(x_api_key: str = Header(default="")) -> None:
    if x_api_key != API_KEY:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid or missing X-API-Key")


class GenerationResponse(BaseModel):
    glb_url: str
    model: str
    generation_id: str


def _release_gpu_memory() -> None:
    """
    Called after every single generation, success or failure -- the one
    thing that must never happen on this host is a resident model
    silently accumulating VRAM across requests. `gc.collect()` first so
    Python actually drops the last references before CUDA is asked to
    free the memory backing them.
    """
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
        torch.cuda.synchronize()


def _load_and_preprocess_image(raw_bytes: bytes) -> Image.Image:
    """
    Supplier photos from HHC/Markaz-style local fulfillment networks
    vary a lot in quality/background/aspect ratio -- both TRELLIS and
    Hunyuan3D-2.1 expect a reasonably clean subject image, and both
    degrade badly on a busy/cluttered background (the model spends its
    capacity trying to reconstruct background geometry instead of the
    actual product). Background removal via `rembg` (a real, well-
    maintained open-source library, not a placeholder) is applied before
    either model ever sees the image -- this is the single highest-
    leverage preprocessing step for messy supplier photos specifically.
    """
    import io

    from rembg import remove

    try:
        image = Image.open(io.BytesIO(raw_bytes))
        image.load()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"could not decode image: {exc}") from exc

    if image.mode != "RGBA":
        image = image.convert("RGBA")

    # Background removal returns RGBA with a real alpha matte -- both
    # pipelines accept this directly; TRELLIS in particular expects
    # transparent-background input for its default preprocessing.
    try:
        image = remove(image)
    except Exception as exc:
        # A background-removal failure (e.g. a corrupt/unusual supplier
        # image) must not be fatal to the whole request -- fall back to
        # the original image rather than 500ing on something the actual
        # 3D model might still handle fine.
        logger.warning("background removal failed, proceeding with original image: %s", exc)

    # Downscale (never upscale) oversized supplier photos -- both models
    # have their own internal resolution expectations and gain nothing
    # from a 4000px source image, just more VRAM/time spent resizing
    # internally. Aspect ratio preserved.
    image.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION), Image.LANCZOS)
    return image


def _save_glb_and_build_url(glb_bytes_or_path, *, prefix: str) -> tuple[str, str]:
    generation_id = uuid.uuid4().hex
    filename = f"{prefix}-{generation_id}.glb"
    dest = OUTPUT_DIR / filename

    if isinstance(glb_bytes_or_path, (str, Path)):
        Path(glb_bytes_or_path).rename(dest)
    else:
        dest.write_bytes(glb_bytes_or_path)

    url = f"{PUBLIC_BASE_URL}/outputs/{filename}"
    return generation_id, url


# --- TRELLIS ---------------------------------------------------------------


def _run_trellis(image: Image.Image) -> Path:
    """
    Real TRELLIS usage (microsoft/TRELLIS, SLAT representation):
    `TrellisImageTo3DPipeline.from_pretrained(...)`, `.run(image)` returns
    a dict with a `gaussian` and `mesh` representation, and
    `postprocessing_utils.to_glb(...)` bakes them into one textured GLB.
    Constructed fresh and deleted at the end of this function -- see
    module docstring.
    """
    from trellis.pipelines import TrellisImageTo3DPipeline
    from trellis.utils import postprocessing_utils

    logger.info("loading TRELLIS pipeline (%s) onto cuda", TRELLIS_MODEL_ID)
    pipeline = TrellisImageTo3DPipeline.from_pretrained(TRELLIS_MODEL_ID)
    pipeline.cuda()

    try:
        outputs = pipeline.run(
            image,
            seed=1,
            # Both representations requested: TRELLIS's glb export needs
            # the Gaussian splat output for texture baking and the mesh
            # output for geometry -- exporting from only one gives a
            # worse (untextured or lower-fidelity) result.
            formats=["gaussian", "mesh"],
        )

        glb = postprocessing_utils.to_glb(
            outputs["gaussian"][0],
            outputs["mesh"][0],
            # Simplify the raw mesh before export -- an unsimplified
            # TRELLIS mesh is far denser than any e-commerce 3D viewer
            # (including Shopify's) needs, and bloats load time in the
            # storefront for no visual benefit at product-viewer scale.
            simplify=0.95,
            texture_size=1024,
        )

        tmp_path = Path(f"/tmp/trellis-{uuid.uuid4().hex}.glb")
        glb.export(str(tmp_path))
        return tmp_path
    finally:
        # Explicit teardown, not just letting `pipeline` fall out of
        # scope -- del + empty_cache + gc.collect is the combination
        # that actually releases CUDA memory promptly; relying on
        # Python's GC alone to notice a large CUDA-backed object is dead
        # can lag long enough to OOM the very next request.
        del pipeline
        _release_gpu_memory()


# --- Hunyuan3D-2.1 -----------------------------------------------------------


def _run_hunyuan(image: Image.Image) -> Path:
    """
    Real Hunyuan3D-2.1 usage (tencent/Hunyuan3D-2.1, `hy3dgen` package):
    shape generation via `Hunyuan3DDiTFlowMatchingPipeline` (flow-
    matching diffusion transformer -> raw mesh geometry), then PBR
    texture/material baking via the separate `Hunyuan3DPaintPipeline`
    (this is what "2.1" added over 2.0 -- real PBR materials, not just
    vertex colors). The two stages are loaded and torn down
    *sequentially*, not held on the GPU together -- see module
    docstring's VRAM strategy.
    """
    from hy3dgen.shapegen import Hunyuan3DDiTFlowMatchingPipeline
    from hy3dgen.texgen import Hunyuan3DPaintPipeline

    logger.info("loading Hunyuan3D-2.1 shape pipeline (%s) onto cuda", HUNYUAN_MODEL_ID)
    shape_pipeline = Hunyuan3DDiTFlowMatchingPipeline.from_pretrained(HUNYUAN_MODEL_ID)
    shape_pipeline = shape_pipeline.to("cuda")
    try:
        mesh = shape_pipeline(image=image)[0]
    finally:
        del shape_pipeline
        _release_gpu_memory()

    logger.info("loading Hunyuan3D-2.1 PBR paint pipeline (%s) onto cuda", HUNYUAN_MODEL_ID)
    paint_pipeline = Hunyuan3DPaintPipeline.from_pretrained(HUNYUAN_MODEL_ID)
    paint_pipeline = paint_pipeline.to("cuda")
    try:
        # Bakes real PBR (albedo/metallic/roughness) materials onto the
        # shape-stage mesh, using the same input image as texture
        # reference -- this is the step that produces a genuinely
        # web/Shopify-viewer-ready textured asset, not a flat gray mesh.
        textured_mesh = paint_pipeline(mesh, image=image)
    finally:
        del paint_pipeline
        _release_gpu_memory()

    tmp_path = Path(f"/tmp/hunyuan-{uuid.uuid4().hex}.glb")
    textured_mesh.export(str(tmp_path))
    return tmp_path


# --- Stable Fast 3D (SF3D) ---------------------------------------------------


def _run_sf3d(image: Image.Image, *, bake_resolution: int, remesh_option: str, vertex_count: int) -> Path:
    """
    Real SF3D usage (stabilityai/stable-fast-3d, `sf3d` package):
    `SF3D.from_pretrained(...)` loads the single feed-forward model,
    `.run_image(image, bake_resolution=..., remesh_option=..., vertex_count=...)`
    returns a trimesh-backed mesh with baked PBR textures directly --
    unlike Hunyuan3D-2.1, there's no separate shape/paint stage to load
    and tear down sequentially, so this function (and its VRAM teardown)
    is a single block, not two.

    `remesh_option` is one of SF3D's own real values: "none" (keep the
    raw predicted mesh), "triangle", or "quad" -- "triangle" is what this
    service defaults to for the main app's automatic per-product
    generation (see _QUALITY_PRESETS-equivalent defaults documented on
    the caller side, app/integrations/three_d_generation.py), since an
    unremeshed SF3D output is denser than a storefront 3D viewer needs.
    `vertex_count` of -1 means "let SF3D decide" (its own default); a
    positive value targets that many vertices after remeshing, trading
    fidelity for a smaller/faster-loading file -- the actual mechanism
    behind this service's "optimize for fast web loading" support.
    """
    from sf3d.system import SF3D

    logger.info("loading SF3D pipeline (%s) onto cuda", SF3D_MODEL_ID)
    model = SF3D.from_pretrained(SF3D_MODEL_ID, config_name="config.yaml", weight_name="model.safetensors")
    model.eval()
    model = model.cuda()

    try:
        mesh, _glob_dict = model.run_image(
            image,
            bake_resolution=bake_resolution,
            remesh_option=remesh_option,
            vertex_count=vertex_count,
        )
        tmp_path = Path(f"/tmp/sf3d-{uuid.uuid4().hex}.glb")
        mesh.export(str(tmp_path), include_normals=True)
        return tmp_path
    finally:
        del model
        _release_gpu_memory()


# --- Endpoints ---------------------------------------------------------------


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "cuda_available": torch.cuda.is_available(),
        "cuda_device": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
    }


@app.post("/generate/trellis", response_model=GenerationResponse, dependencies=[Depends(require_api_key)])
async def generate_trellis(image: UploadFile = File(...)) -> GenerationResponse:
    if not torch.cuda.is_available():
        raise HTTPException(status_code=503, detail="no CUDA device available on this host")

    raw_bytes = await image.read()
    pil_image = _load_and_preprocess_image(raw_bytes)

    async with _gpu_lock:
        # Runs the actual (synchronous, GPU-bound) pipeline in a worker
        # thread so this doesn't block the event loop for the full
        # generation duration -- the lock still ensures only one
        # generation (TRELLIS or Hunyuan) runs at a time across the
        # whole process.
        import asyncio

        try:
            glb_path = await asyncio.to_thread(_run_trellis, pil_image)
        except Exception as exc:
            logger.exception("TRELLIS generation failed")
            raise HTTPException(status_code=500, detail=f"TRELLIS generation failed: {exc}") from exc

    generation_id, url = _save_glb_and_build_url(glb_path, prefix="trellis")
    return GenerationResponse(glb_url=url, model="trellis", generation_id=generation_id)


@app.post("/generate/sf3d", response_model=GenerationResponse, dependencies=[Depends(require_api_key)])
async def generate_sf3d(
    image: UploadFile = File(...),
    bake_resolution: int = Form(default=1024),
    remesh_option: str = Form(default="triangle"),
    vertex_count: int = Form(default=-1),
) -> GenerationResponse:
    if not torch.cuda.is_available():
        raise HTTPException(status_code=503, detail="no CUDA device available on this host")
    if remesh_option not in ("none", "triangle", "quad"):
        raise HTTPException(status_code=400, detail="remesh_option must be one of: none, triangle, quad")

    raw_bytes = await image.read()
    pil_image = _load_and_preprocess_image(raw_bytes)

    async with _gpu_lock:
        import asyncio

        try:
            glb_path = await asyncio.to_thread(
                _run_sf3d,
                pil_image,
                bake_resolution=bake_resolution,
                remesh_option=remesh_option,
                vertex_count=vertex_count,
            )
        except Exception as exc:
            logger.exception("SF3D generation failed")
            raise HTTPException(status_code=500, detail=f"SF3D generation failed: {exc}") from exc

    generation_id, url = _save_glb_and_build_url(glb_path, prefix="sf3d")
    return GenerationResponse(glb_url=url, model="sf3d", generation_id=generation_id)


@app.post("/generate/hunyuan", response_model=GenerationResponse, dependencies=[Depends(require_api_key)])
async def generate_hunyuan(image: UploadFile = File(...)) -> GenerationResponse:
    if not torch.cuda.is_available():
        raise HTTPException(status_code=503, detail="no CUDA device available on this host")

    raw_bytes = await image.read()
    pil_image = _load_and_preprocess_image(raw_bytes)

    async with _gpu_lock:
        import asyncio

        try:
            glb_path = await asyncio.to_thread(_run_hunyuan, pil_image)
        except Exception as exc:
            logger.exception("Hunyuan3D-2.1 generation failed")
            raise HTTPException(status_code=500, detail=f"Hunyuan3D-2.1 generation failed: {exc}") from exc

    generation_id, url = _save_glb_and_build_url(glb_path, prefix="hunyuan")
    return GenerationResponse(glb_url=url, model="hunyuan3d-2.1", generation_id=generation_id)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc: Exception):
    # Last-resort handler: an unhandled exception on a GPU host should
    # still try to release VRAM before returning, so one bad request
    # doesn't leave the next one OOMing for an unrelated reason.
    logger.exception("unhandled exception")
    _release_gpu_memory()
    return JSONResponse(status_code=500, content={"detail": "internal error"})
