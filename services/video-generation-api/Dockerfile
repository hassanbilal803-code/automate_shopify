# Video generation API -- LTX-Video, single-GPU Coolify deployment.
#
# Meaningfully simpler than the sibling image-to-3d-api/Dockerfile: LTX-
# Video is pure diffusers/transformers with no custom CUDA kernel
# compilation step (no flash-attn/spconv/kaolin/nvdiffrast equivalent),
# so this can use a slim CUDA *runtime* image instead of the `-devel`
# image the 3D service genuinely needs for nvdiffrast's runtime JIT
# compilation. Using `-devel` here would just be a larger image for no
# benefit -- a deliberate difference from the 3D service, not an
# inconsistency.
FROM nvidia/cuda:12.4.1-runtime-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# ffmpeg: imageio-ffmpeg can download its own static binary at runtime,
# but pinning a real system ffmpeg here avoids a first-request cold-start
# download and is more predictable in a locked-down container.
# libgl1: pillow/torchvision's image codecs pull this in transitively on
# some ops even in headless use -- cheap to include, avoids a real,
# common "libGL.so.1" import-time crash.
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3.10 \
    python3.10-dev \
    python3-pip \
    ffmpeg \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

RUN update-alternatives --install /usr/bin/python3 python3 /usr/bin/python3.10 1 \
    && python3 -m pip install --upgrade pip setuptools wheel

WORKDIR /app

# torch/torchvision pinned against the CUDA 12.4 wheel index explicitly
# -- same reasoning as the 3D service's Dockerfile: installing from
# requirements.txt without this index would risk a CPU-only or
# mismatched-CUDA build.
RUN pip install torch==2.4.0 torchvision==0.19.0 --index-url https://download.pytorch.org/whl/cu124

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY main.py .

# Model weights (~10-30GB depending on the LTX-Video variant configured)
# pulled from Hugging Face on first use, not baked into this image --
# mount a persistent Coolify volume at HF_HOME, same reasoning as the 3D
# service, or every restart re-downloads them from scratch.
ENV HF_HOME=/data/huggingface-cache
RUN mkdir -p /data/huggingface-cache /data/outputs

EXPOSE 8000

# Single worker, deliberately -- main.py's asyncio.Lock assumes exactly
# one process holds the GPU. See main.py's own module docstring.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
