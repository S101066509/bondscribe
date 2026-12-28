FROM node:22-bookworm-slim AS web-build

WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./frontend/
RUN npm ci --prefix frontend
COPY frontend ./frontend
RUN npm --prefix frontend run build

FROM python:3.12-slim-bookworm AS runtime

ARG TARGETARCH

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    BOND_PROJECT_ROOT=/app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libgomp1 nodejs \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.lock requirements.in pyproject.toml alembic.ini VERSION ./
RUN set -eux; \
    case "$TARGETARCH" in \
      arm64) TORCH_CPU_HASH=75941d429aaf4450bcd364345d7677e2d54aad45b38fbfcb1c0552450a6e9c40 ;; \
      amd64) TORCH_CPU_HASH=0955c7e3446326293f48af18fad67872fa31dee5a36a87690eb9e5be8b465be3 ;; \
      *) echo "Unsupported Docker architecture for the pinned CPU PyTorch wheel: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    awk '/^torch==/ { skip = 1 } skip && /^[[:alnum:]_.+-]+==/ && !/^torch==/ { skip = 0 } !skip { print }' requirements.lock > /tmp/requirements-no-torch.lock; \
    python -m pip install --no-cache-dir --no-deps --require-hashes --only-binary=:all: -r /tmp/requirements-no-torch.lock; \
    printf 'torch==2.15.0+cpu --hash=sha256:%s\n' "$TORCH_CPU_HASH" > /tmp/torch-cpu.lock; \
    python -m pip install --no-cache-dir --no-deps --require-hashes --only-binary=:all: \
      --index-url https://download.pytorch.org/whl/cpu \
      -r /tmp/torch-cpu.lock; \
    python -m pip check; \
    rm /tmp/requirements-no-torch.lock /tmp/torch-cpu.lock

COPY src ./src
COPY alembic ./alembic
COPY fixtures ./fixtures
COPY frontend/server.mjs ./frontend/server.mjs
COPY scripts/container_start.py ./scripts/container_start.py
COPY --from=web-build /app/.dev/build/web ./web

RUN mkdir -p /var/lib/bondscribe/data /var/lib/bondscribe/models/huggingface /var/lib/bondscribe/logs

EXPOSE 3000 8010
CMD ["python", "scripts/container_start.py"]
