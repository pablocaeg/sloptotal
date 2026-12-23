FROM python:3.14-slim AS builder

WORKDIR /build

# TORCH_INDEX selects the PyTorch wheel index, TORCH_VERSION optionally pins
# torch. The defaults reproduce the CPU-only image exactly. For an NVIDIA GPU,
# build with e.g. --build-arg TORCH_INDEX=https://download.pytorch.org/whl/cu130
# (docker/docker-compose.gpu.yml does this); for AMD ROCm use
# docker/Dockerfile.rocm instead, because ROCm wheels link against ROCm
# user-space libraries that only exist for Ubuntu, not this Debian base.
# When pinning, keep TORCH_VERSION equal to the CPU image's torch version:
# the indexes resolve different latest versions, and upgrading or downgrading
# torch can move scores. README.md, "Configuration", "GPU with Docker".
ARG TORCH_INDEX=https://download.pytorch.org/whl/cpu
ARG TORCH_VERSION=

COPY requirements.txt .
# Default build: the exact install the CPU image has always used. pip pools
# PyPI with the CPU index named in requirements.txt, and the +cpu local tag
# outranks PyPI's plain wheel of the same version.
# GPU build: torch must install from TORCH_INDEX alone. pip pools every index
# it is given and PyPI's plain torch wheel is newer than the index's
# +cu130/+rocm build, so a pooled install would silently pick the wrong wheel.
# torch installs first; the rest then installs from PyPI over it (no package
# in requirements.txt hard-depends on torch).
RUN if [ -n "$TORCH_VERSION" ]; then \
        echo "torch==$TORCH_VERSION" > constraints.txt; \
    else \
        touch constraints.txt; \
    fi && \
    if [ "$TORCH_INDEX" = "https://download.pytorch.org/whl/cpu" ]; then \
        pip install --no-cache-dir --prefix=/install \
            -c constraints.txt -r requirements.txt; \
    else \
        pip install --no-cache-dir --prefix=/install \
            --index-url "$TORCH_INDEX" -c constraints.txt "torch>=2.2" && \
        grep -v -e '^--extra-index-url https://download.pytorch.org/whl/cpu' \
            -e '^torch' requirements.txt > requirements-rest.txt && \
        pip install --no-cache-dir --prefix=/install -r requirements-rest.txt; \
    fi

FROM python:3.14-slim

WORKDIR /app

# libfribidi lets Pillow's text layout (raqm) shape Arabic and Devanagari on
# report preview cards (app/og); Pillow's wheels load it at runtime.
RUN apt-get update && apt-get install -y --no-install-recommends libfribidi0 && \
    rm -rf /var/lib/apt/lists/*

COPY --from=builder /install /usr/local
COPY . .

RUN useradd -r -s /bin/false sloptotal && \
    mkdir -p /app/models /app/data && \
    chown -R sloptotal:sloptotal /app/models /app/data

USER sloptotal

ENV HF_HOME=/app/models
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')" || exit 1

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
