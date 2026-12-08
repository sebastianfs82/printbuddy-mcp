# BuildKit sets BUILDPLATFORM itself; the default serves the legacy builder.
ARG BUILDPLATFORM=linux/amd64

# ── catalog stage ────────────────────────────────────────────────────────────
# The tool catalog is generated from the Printbuddy release the sidecar is built
# for: its FastAPI app is imported and every route classified the way
# Bambuddy's built-in MCP endpoint does it (permissions, admin-only, file
# responses, destructive or not). Bump this tag together with Printbuddy.
# The catalog is the same on every platform, so this stage runs natively.
FROM --platform=$BUILDPLATFORM docker.io/vmhomelabde/printbuddy:v0.2.5.6 AS catalog

WORKDIR /app
COPY catalog/build_catalog.py /catalog/build_catalog.py
RUN mkdir -p /out && PYTHONPATH=/app python /catalog/build_catalog.py /out/catalog.json

# ── base stage: Python and the runtime dependencies ─────────────────────────
FROM docker.io/python:3.13.18-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CATALOG_PATH=/app/catalog.json

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY printbuddy_mcp ./printbuddy_mcp
COPY --from=catalog /out/catalog.json /app/catalog.json

# ── test stage ───────────────────────────────────────────────────────────────
# `docker build --target test .` runs lint and the tests, including the checks
# on the catalog generated above.
FROM base AS test
COPY requirements-dev.txt pyproject.toml ./
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY tests ./tests
RUN ruff check printbuddy_mcp tests \
    && ruff format --check printbuddy_mcp tests \
    && python -m pytest

# ── runtime stage (default) ──────────────────────────────────────────────────
FROM base AS runtime

ARG VERSION=dev
ENV PRINTBUDDY_MCP_VERSION=${VERSION}

RUN useradd --system --uid 10001 --no-create-home mcp
USER 10001

EXPOSE 3000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:3000/healthz', timeout=4)" || exit 1

ENTRYPOINT ["python", "-m", "printbuddy_mcp"]
