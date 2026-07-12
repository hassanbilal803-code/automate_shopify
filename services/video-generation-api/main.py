"""
Video generation API -- serves Lightricks/LTX-Video (diffusers'
`LTXPipeline`/`LTXImageToVideoPipeline`) behind two REST endpoints, for a
single-GPU cloud host deployed via Coolify. Sibling service to
../image-to-3d-api -- same VRAM-management shape (one generation on the
GPU at a time, full teardown after each), same auth/output-serving
pattern, deliberately consistent rather than reinvented.

IMPORTANT, read before deploying: written against diffusers' real,
current, documented `LTXPipeline`/`LTXImageToVideoPipeline` API
(confirmed live via Hugging Face's own diffusers docs this session,
including the real default `width=704, height=480, num_frames=161`, the
real "width/height must be divisible by 32" constraint, and the real
"~10GB VRAM" figure for the base checkpoint) -- but, same honest caveat
as the 3D service, this has NOT been executed against a real GPU in this
environment. LTX-Video itself is lower-risk than TRELLIS/Hunyuan3D-2.1 in
one specific way: it's pure diffusers/transformers, no custom CUDA
kernel compilation (no flash-attn/spconv/kaolin/nvdiffrast equivalent),
so the Dockerfile here is meaningfully simpler and has less to go wrong
on first build -- but the model weights (~20-30GB across variants) still
need a real download and a real GPU to confirm end-to-end.

Image-to-video (`/generate/video/image-to-video`) is the primary
endpoint for the actual use case (turning a product photo into a short
product-ad clip) -- text-to-video is included too since a UGC-style
intro/outro clip with no product photo is a real, separate use case, not
because both were free to add.
"""
from __future__ import annotations

import asyncio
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
logger = logging.getLogger("video_generation_api")

# --- Config ------------------------------------------------------------
API_KEY = os.environ.get("VIDEO_GENERATION_API_KEY")
if not API_KEY:
    raise RuntimeError("VIDEO_GENERATION_API_KEY must be set -- refusing to start an unauthenticated GPU endpoint")

OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "/data/outputs"))
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://localhost:8001").rstrip("/")

# The plain (non-distilled) base checkpoint -- simplest, most-documented
# usage pattern, ~10GB VRAM, real num_inference_steps=50 quality. A
# distilled variant (e.g. Lightricks/LTX-Video-0.9.7-distilled) trades
# some quality for far fewer inference steps (4-10) and is a real,
# same-shape config change here, not a code change, once you've tested
# the base model and want faster/cheaper generations.
LTX_MODEL_ID = os.environ.get("LTX_MODEL_ID", "Lightricks/LTX-Video")

# Real diffusers-documented defaults for this model -- 704x480, div-by-32
# constrained. Overridable per-request within that constraint (see
# _validate_dimensions below), these env vars just set the default when
# a caller doesn't specify.
DEFAULT_WIDTH = int(os.environ.get("DEFAULT_WIDTH", "704"))
DEFAULT_HEIGHT = int(os.environ.get("DEFAULT_HEIGHT", "480"))
DEFAULT_NUM_FRAMES = int(os.environ.get("DEFAULT_NUM_FRAMES", "121"))  # ~5s at 24fps, shorter than the docs' 161-frame example -- a product ad clip doesn't need a ~6.7s default
DEFAULT_FPS = int(os.environ.get("DEFAULT_FPS", "24"))
DEFAULT_NUM_INFERENCE_STEPS = int(os.environ.get("DEFAULT_NUM_INFERENCE_STEPS", "50"))

DEFAULT_NEGATIVE_PROMPT = "worst quality, inconsistent motion, blurry, jittery, distorted"

_gpu_lock: asyncio.Lock | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _gpu_lock
    _gpu_lock = asyncio.Lock()
    logger.info("video-generation-api starting up. CUDA available: %s", torch.cuda.is_available())
    if not torch.cuda.is_available():
        logger.warning("CUDA is NOT available in this process -- generation endpoints will fail at inference time.")
    yield
    logger.info("video-generation-api shutting down.")


app = FastAPI(title="Video Generation API (LTX-Video)", version="1.0.0", lifespan=lifespan)
app.mount("/outputs", StaticFiles(directory=str(OUTPUT_DIR)), name="outputs")


def require_api_key(x_api_key: str = Header(default="")) -> None:
    if x_api_key != API_KEY:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid or missing X-API-Key")


class GenerationResponse(BaseModel):
    video_url: str
    model: str
    generation_id: str
    width: int
    height: int
    num_frames: int
    fps: int


def _release_gpu_memory() -> None:
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
        torch.cuda.synchronize()


def _validate_dimensions(width: int, height: int) -> None:
    """
    Real diffusers-documented constraint for LTX-Video pipelines: both
    dimensions must be divisible by 32 (tied to the model's VAE spatial
    compression ratio) -- confirmed via diffusers' own current parameter
    docs, not assumed. Rejecting early with a clear message beats a
    confusing shape-mismatch error deep inside the VAE.
    """
    if width % 32 != 0 or height % 32 != 0:
        raise HTTPException(
            status_code=400,
            detail=f"width and height must both be divisible by 32 (got {width}x{height})",
        )


def _load_and_prepare_image(raw_bytes: bytes, *, max_dimension: int = 1536) -> Image.Image:
    import io

    try:
        image = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"could not decode image: {exc}") from exc
    image.thumbnail((max_dimension, max_dimension), Image.LANCZOS)
    return image


def _save_video_and_build_url(tmp_path: Path, *, prefix: str) -> tuple[str, str]:
    generation_id = uuid.uuid4().hex
    filename = f"{prefix}-{generation_id}.mp4"
    dest = OUTPUT_DIR / filename
    tmp_path.rename(dest)
    return generation_id, f"{PUBLIC_BASE_URL}/outputs/{filename}"


# --- Text-to-video -----------------------------------------------------


def _run_text_to_video(
    *, prompt: str, negative_prompt: str, width: int, height: int, num_frames: int, num_inference_steps: int, fps: int
) -> Path:
    """
    Real diffusers usage: `LTXPipeline.from_pretrained(...)`, called with
    prompt/negative_prompt/width/height/num_frames/num_inference_steps,
    `.frames[0]` is the decoded PIL frame list, exported via
    `diffusers.utils.export_to_video`. Constructed fresh and torn down
    at the end of this function -- same VRAM discipline as the 3D
    service.
    """
    from diffusers import LTXPipeline
    from diffusers.utils import export_to_video

    logger.info("loading LTXPipeline (%s) onto cuda for text-to-video", LTX_MODEL_ID)
    pipeline = LTXPipeline.from_pretrained(LTX_MODEL_ID, torch_dtype=torch.bfloat16)
    pipeline.to("cuda")

    try:
        frames = pipeline(
            prompt=prompt,
            negative_prompt=negative_prompt,
            width=width,
            height=height,
            num_frames=num_frames,
            num_inference_steps=num_inference_steps,
        ).frames[0]

        tmp_path = Path(f"/tmp/ltx-t2v-{uuid.uuid4().hex}.mp4")
        export_to_video(frames, str(tmp_path), fps=fps)
        return tmp_path
    finally:
        del pipeline
        _release_gpu_memory()


# --- Image-to-video ------------------------------------------------------


def _run_image_to_video(
    *,
    image: Image.Image,
    prompt: str,
    negative_prompt: str,
    width: int,
    height: int,
    num_frames: int,
    num_inference_steps: int,
    fps: int,
) -> Path:
    """
    Real diffusers usage: `LTXImageToVideoPipeline.from_pretrained(...)`,
    same call shape as text-to-video plus the source `image` -- this is
    the primary endpoint for the actual product-video-ad use case
    (animate a real/generated product photo into a short clip), not
    text-to-video, which has no way to guarantee the actual product
    appears in frame.
    """
    from diffusers import LTXImageToVideoPipeline
    from diffusers.utils import export_to_video

    logger.info("loading LTXImageToVideoPipeline (%s) onto cuda for image-to-video", LTX_MODEL_ID)
    pipeline = LTXImageToVideoPipeline.from_pretrained(LTX_MODEL_ID, torch_dtype=torch.bfloat16)
    pipeline.to("cuda")

    try:
        frames = pipeline(
            image=image,
            prompt=prompt,
            negative_prompt=negative_prompt,
            width=width,
            height=height,
            num_frames=num_frames,
            num_inference_steps=num_inference_steps,
        ).frames[0]

        tmp_path = Path(f"/tmp/ltx-i2v-{uuid.uuid4().hex}.mp4")
        export_to_video(frames, str(tmp_path), fps=fps)
        return tmp_path
    finally:
        del pipeline
        _release_gpu_memory()


# --- Endpoints -----------------------------------------------------------


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "cuda_available": torch.cuda.is_available(),
        "cuda_device": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
        "model": LTX_MODEL_ID,
    }


@app.post(
    "/generate/video/text-to-video", response_model=GenerationResponse, dependencies=[Depends(require_api_key)]
)
async def generate_text_to_video(
    prompt: str = Form(...),
    negative_prompt: str = Form(default=DEFAULT_NEGATIVE_PROMPT),
    width: int = Form(default=DEFAULT_WIDTH),
    height: int = Form(default=DEFAULT_HEIGHT),
    num_frames: int = Form(default=DEFAULT_NUM_FRAMES),
    num_inference_steps: int = Form(default=DEFAULT_NUM_INFERENCE_STEPS),
    fps: int = Form(default=DEFAULT_FPS),
) -> GenerationResponse:
    if not torch.cuda.is_available():
        raise HTTPException(status_code=503, detail="no CUDA device available on this host")
    _validate_dimensions(width, height)

    async with _gpu_lock:
        try:
            video_path = await asyncio.to_thread(
                _run_text_to_video,
                prompt=prompt,
                negative_prompt=negative_prompt,
                width=width,
                height=height,
                num_frames=num_frames,
                num_inference_steps=num_inference_steps,
                fps=fps,
            )
        except Exception as exc:
            logger.exception("text-to-video generation failed")
            raise HTTPException(status_code=500, detail=f"generation failed: {exc}") from exc

    generation_id, url = _save_video_and_build_url(video_path, prefix="t2v")
    return GenerationResponse(
        video_url=url, model=LTX_MODEL_ID, generation_id=generation_id, width=width, height=height,
        num_frames=num_frames, fps=fps,
    )


@app.post(
    "/generate/video/image-to-video", response_model=GenerationResponse, dependencies=[Depends(require_api_key)]
)
async def generate_image_to_video(
    image: UploadFile = File(...),
    prompt: str = Form(...),
    negative_prompt: str = Form(default=DEFAULT_NEGATIVE_PROMPT),
    width: int = Form(default=DEFAULT_WIDTH),
    height: int = Form(default=DEFAULT_HEIGHT),
    num_frames: int = Form(default=DEFAULT_NUM_FRAMES),
    num_inference_steps: int = Form(default=DEFAULT_NUM_INFERENCE_STEPS),
    fps: int = Form(default=DEFAULT_FPS),
) -> GenerationResponse:
    if not torch.cuda.is_available():
        raise HTTPException(status_code=503, detail="no CUDA device available on this host")
    _validate_dimensions(width, height)

    raw_bytes = await image.read()
    pil_image = _load_and_prepare_image(raw_bytes)

    async with _gpu_lock:
        try:
            video_path = await asyncio.to_thread(
                _run_image_to_video,
                image=pil_image,
                prompt=prompt,
                negative_prompt=negative_prompt,
                width=width,
                height=height,
                num_frames=num_frames,
                num_inference_steps=num_inference_steps,
                fps=fps,
            )
        except Exception as exc:
            logger.exception("image-to-video generation failed")
            raise HTTPException(status_code=500, detail=f"generation failed: {exc}") from exc

    generation_id, url = _save_video_and_build_url(video_path, prefix="i2v")
    return GenerationResponse(
        video_url=url, model=LTX_MODEL_ID, generation_id=generation_id, width=width, height=height,
        num_frames=num_frames, fps=fps,
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc: Exception):
    logger.exception("unhandled exception")
    _release_gpu_memory()
    return JSONResponse(status_code=500, content={"detail": "internal error"})
