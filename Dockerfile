# syntax=docker/dockerfile:1

# ── Swiss Job Hunter — MCP server ────────────────────────────────────────────
# Scrapers (httpx + Playwright/Chromium), SQLite job store, MCP over stdio or
# streamable HTTP. State lives in /data — mount a volume there.
FROM python:3.12-slim

# Links the published GHCR package to its repository (access + repo page).
LABEL org.opencontainers.image.source="https://github.com/ppoinha/swissjobhunter" \
      org.opencontainers.image.description="MCP server: search Swiss job boards and match jobs to your CV" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # Shared, non-root-readable browser location.
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    DATA_DIR=/data \
    # Only used with MCP_TRANSPORT=streamable-http: listen on all interfaces
    # inside the container (publish the port on 127.0.0.1 on the host).
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8000

WORKDIR /app

# Dependencies first, for layer caching: they only change with pyproject.toml.
COPY pyproject.toml ./
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']))" \
        > /tmp/requirements.txt \
    && pip install -r /tmp/requirements.txt

# Playwright's bundled Node needs libatomic before `--with-deps` can install the
# rest; a fresh build (no cached layers) fails with exit code 127 without it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# Chromium for the JavaScript-rendered boards (swissdevjobs.ch,
# efinancialcareers.ch), matching the installed Playwright version, plus its
# system libraries.
RUN playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY README.md ./
COPY swissjobhunter ./swissjobhunter
RUN pip install --no-deps .

# Run as an unprivileged user; /data is owned by it so a fresh named volume
# inherits the right permissions.
RUN useradd --create-home --uid 1000 app \
    && mkdir -p /data \
    && chown app:app /data
USER app
VOLUME ["/data"]

EXPOSE 8000

# Default transport is stdio (the MCP client runs `docker run -i …`).
# Set MCP_TRANSPORT=streamable-http to serve http://<host>:8000/mcp instead.
ENTRYPOINT ["swissjobhunter-mcp"]
