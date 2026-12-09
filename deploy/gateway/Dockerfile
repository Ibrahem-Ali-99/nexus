# syntax=docker/dockerfile:1
# NEXUS gateway image: the gateway, admin API, migration CLI and mock provider (one image,
# different commands). Base images are pinned by digest (SECURITY §9); dependencies come from the
# hash-pinned uv.lock (ADR-014). Build from the repository root:
#   docker build -f deploy/gateway/Dockerfile -t nexus-gateway .
FROM ghcr.io/astral-sh/uv:0.12.1@sha256:cf4eedcaa81655197f625739489effcbe71b61ceb1506f332c3facae5deceded AS uv

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS runtime
# Debian security updates on top of the pinned base, which upstream rebuilds only periodically
# (Trivy, F2). This trades bit-for-bit reproducibility for patched system libraries.
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
 && apt-get clean && rm -rf /var/lib/apt/lists/*
RUN useradd --system --uid 10001 --user-group --home-dir /app nexus \
 && mkdir -p /app/data/spill && chown -R nexus:nexus /app
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY deploy/seed ./deploy/seed
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    NEXUS_DATA_DIR=/app/data NEXUS_USAGE_SPILL_DIR=/app/data/spill
USER nexus
EXPOSE 8080
CMD ["python", "-m", "nexus.serve"]

# Demo tooling only (seed script, evaluation runner): adds git, which the runner uses to record
# provenance and refuse dirty trees. Never used for the gateway itself.
FROM runtime AS demo
USER root
RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*
USER nexus
