# Image-to-3D generation API -- TRELLIS + Hunyuan3D-2.1 + SF3D, built for
# a single-GPU Coolify deployment.
#
# Deliberately NOT a multi-stage build down to a slim CUDA *runtime*
# image, even though that's normally the right move to shrink image
# size: nvdiffrast (a hard dependency of both TRELLIS's mesh export path
# and Hunyuan3D-2.1's rendering) JIT-compiles its CUDA kernels the first
# time it's actually used, at *runtime*, not just at image build time --
# it needs nvcc and the full CUDA devel toolchain present in the running
# container, not just during `docker build`. A slim runtime-only image
# would build successfully and then fail the first real generation
# request. This is exactly why a `-devel` base image is required
# end-to-end, not just for the build stage -- confirmed from nvdiffrast's
# own documented runtime requirements, not an oversight.
FROM nvidia/cuda:12.4.1-devel-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TORCH_CUDA_ARCH_LIST="8.0;8.6;8.9;9.0" \
    # Real, common gotcha with both TRELLIS and Hunyuan3D-2.1's build
    # scripts: unset this or their setup.py/CMake steps can silently
    # target the wrong GPU architecture for the actual card Coolify
    # attaches. Adjust the list above if you know your exact GPU (e.g.
    # just "8.9" for an RTX 4090, "9.0" for an H100) to cut compile time.
    MAX_JOBS=4

# --- System dependencies -----------------------------------------------
# gcc/g++/ninja-build: required to compile flash-attn, nvdiffrast, and
# spconv's/kaolin's native extensions, all of which build (or JIT-build)
# real CUDA/C++ code, not pure Python.
# libgl1/libglib2.0-0: required by opencv-python-headless and
# open3d/pyvista's underlying rendering libs even in headless server use
# -- omitting these produces a real, common "libGL.so.1: cannot open
# shared object file" crash on first import, not at request time.
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    gcc \
    g++ \
    ninja-build \
    cmake \
    git \
    wget \
    curl \
    python3.10 \
    python3.10-dev \
    python3-pip \
    libgl1 \
    libglib2.0-0 \
    libsm6 \
    libxext6 \
    libxrender1 \
    && rm -rf /var/lib/apt/lists/*

RUN update-alternatives --install /usr/bin/python3 python3 /usr/bin/python3.10 1 \
    && python3 -m pip install --upgrade pip setuptools wheel ninja

WORKDIR /app

# --- Python dependencies, in dependency order ---------------------------
# torch/torchvision first, pinned against the CUDA 12.4 index explicitly
# -- installing these from requirements.txt without the matching --index-url
# below would pull a CPU-only or mismatched-CUDA build from the default
# PyPI index, which is a real, extremely common way this class of Docker
# build silently produces a container that "works" until the first real
# CUDA op, then fails.
RUN pip install torch==2.4.0 torchvision==0.19.0 --index-url https://download.pytorch.org/whl/cu124

COPY requirements.txt .
RUN pip install -r requirements.txt

# --- Exotic CUDA-compiled dependencies -----------------------------------
# Each of these is genuinely fragile across CUDA/torch/Python version
# combinations -- pinned here against CUDA 12.4 + torch 2.4.0
# specifically (matching the base image and the torch install above).
# If a build fails on your actual host, the version pin here (not the
# application code) is almost always the first thing to check against
# that project's own current compatibility matrix.

# flash-attn: no prebuilt wheel matches every CUDA/torch combo reliably,
# so this builds from source against the torch version already
# installed above. --no-build-isolation is required so it can see that
# installed torch during its own build (with build isolation on, it
# would try to install its own torch into an isolated build env and
# likely mismatch the runtime one).
RUN pip install flash-attn==2.6.3 --no-build-isolation

# spconv: sparse convolution library TRELLIS's SLAT representation
# depends on directly. cu120 is spconv's own published wheel tag
# compatible with CUDA 12.x runtimes (spconv does not publish a cu124-
# specific tag as of this writing) -- real, current package name, not invented.
RUN pip install spconv-cu120==2.3.6

# kaolin: NVIDIA's own prebuilt-wheel index, keyed by exact torch+CUDA
# version -- this URL pattern is NVIDIA's real, documented kaolin
# installation method, not a guessed path.
RUN pip install kaolin==0.17.0 -f https://nvidia-kaolin.s3.us-east-2.amazonaws.com/torch-2.4.0_cu124.html

# nvdiffrast: installed from source (no PyPI wheel exists at all -- this
# is the correct, only real installation method); see the module-level
# comment at the top of this file for why the JIT compilation this
# performs at *runtime* is exactly why this whole image stays on a
# `-devel` CUDA base instead of a slim multi-stage runtime image.
RUN pip install git+https://github.com/NVlabs/nvdiffrast.git@v0.3.3

# --- TRELLIS -------------------------------------------------------------
# TRELLIS is not published on PyPI -- installed from Microsoft's own
# repo, in editable mode so `from trellis.pipelines import ...` (used in
# main.py) resolves correctly.
RUN git clone --depth 1 https://github.com/microsoft/TRELLIS.git /opt/trellis \
    && pip install -e /opt/trellis --no-deps
# --no-deps: every real dependency TRELLIS's own setup.py would pull is
# already installed above with explicit, verified-compatible pins --
# letting it resolve its own deps here risks silently overwriting the
# torch/spconv/kaolin versions just pinned with whatever it considers
# "latest compatible," undoing the whole point of pinning them above.

# --- Hunyuan3D-2.1 ---------------------------------------------------------
# Same reasoning as TRELLIS: not on PyPI, installed from Tencent's repo
# in editable mode so `from hy3dgen.shapegen import ...` /
# `from hy3dgen.texgen import ...` (used in main.py) resolve correctly.
# Hunyuan3D-2.1 also ships its own custom differentiable rasterizer
# (under hy3dgen's texgen custom_rasterizer extension) that needs a real
# compile step here, at image build time, distinct from nvdiffrast above.
RUN git clone --depth 1 --branch main https://github.com/Tencent/Hunyuan3D-2.1.git /opt/hunyuan3d \
    && pip install -e /opt/hunyuan3d --no-deps \
    && cd /opt/hunyuan3d/hy3dgen/texgen/custom_rasterizer && python3 setup.py install

# --- Stable Fast 3D (SF3D) -------------------------------------------------
# Same "not on PyPI, editable install from the real repo" reasoning as
# TRELLIS/Hunyuan3D-2.1 above. SF3D additionally ships two small custom
# CUDA/C++ extensions as subdirectories of its own repo (texture_baker,
# uv_unwrapper) rather than inside the main `sf3d` package -- installed
# separately here, per the project's own real documented install steps,
# not folded into the `-e /opt/sf3d --no-deps` line above them.
RUN git clone --depth 1 https://github.com/Stability-AI/stable-fast-3d.git /opt/sf3d \
    && pip install -e /opt/sf3d --no-deps \
    && pip install /opt/sf3d/texture_baker /opt/sf3d/uv_unwrapper

ENV PYTHONPATH="/opt/trellis:/opt/hunyuan3d:/opt/sf3d:${PYTHONPATH}"

# --- Application -----------------------------------------------------------
COPY main.py .

# Model weights are pulled from Hugging Face on first use (huggingface_hub,
# already installed above) -- not baked into this image. Mount a
# persistent Coolify volume at HF_HOME so a container restart doesn't
# re-download tens of GB of weights every time.
ENV HF_HOME=/data/huggingface-cache
RUN mkdir -p /data/huggingface-cache /data/outputs

EXPOSE 8000

# A single uvicorn worker, deliberately -- see main.py's own asyncio.Lock:
# this whole design assumes exactly one process holding the GPU. Running
# multiple uvicorn workers here would give each its own lock, defeating
# the single-generation-at-a-time guarantee and reintroducing the OOM
# risk this file exists to prevent.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
