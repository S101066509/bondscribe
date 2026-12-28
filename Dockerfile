FROM node:22-bookworm-slim AS web-build

WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./frontend/
RUN npm ci --prefix frontend
COPY frontend ./frontend
RUN npm --prefix frontend run build

FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    BOND_PROJECT_ROOT=/app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libgomp1 nodejs \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.lock requirements.in pyproject.toml alembic.ini VERSION ./
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.lock

COPY src ./src
COPY alembic ./alembic
COPY fixtures ./fixtures
COPY frontend/server.mjs ./frontend/server.mjs
COPY scripts/container_start.py ./scripts/container_start.py
COPY --from=web-build /app/.dev/build/web ./web

RUN mkdir -p /var/lib/bondscribe/data /var/lib/bondscribe/models/huggingface /var/lib/bondscribe/logs

EXPOSE 3000 8010
CMD ["python", "scripts/container_start.py"]
