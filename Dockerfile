# -----------------------------------------------------------------------------
# Stage 1: build the esbuild frontend bundles (specivo/static/dist/).
#
# The bundles are generated, never committed. This stage runs on the build
# host's native platform: esbuild emits plain JS/CSS, so a multi-arch release
# builds them once instead of under emulation for every target platform.
# -----------------------------------------------------------------------------
FROM --platform=$BUILDPLATFORM node:24-slim AS frontend

WORKDIR /build/frontend

# Lockfile first so the dependency install stays cached until it changes.
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund

# build.js writes to ../specivo/static/dist, i.e. /build/specivo/static/dist.
COPY frontend/ ./
RUN npm run build

# Use the same Python and OS in the dependency builder and both runtimes.
FROM python:3.14-slim AS python-base
RUN apt-get update -qq && apt-get upgrade -y -qq && rm -rf /var/lib/apt/lists/*

FROM ghcr.io/astral-sh/uv:0.11.7@sha256:240fb85ab0f263ef12f492d8476aa3a2e4e1e333f7d67fbdd923d00a506a516a AS uv
FROM python-base AS python-build
WORKDIR /app

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never

# Cache the dependency download independently of the application source.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project
COPY . .
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev \
    && python -m compileall -q /app/specivo /app/alembic \
    && chmod -R u+rwX,go+rX,go-w /app

FROM python-base AS runtime

# Fixed IDs for files on host mounts. Override with a build argument if needed.
ARG SPECIVO_UID=10001
ARG SPECIVO_GID=10001
RUN groupadd --system --gid "$SPECIVO_GID" specivo \
    && useradd --system --uid "$SPECIVO_UID" --gid specivo \
       --home-dir /home/specivo --create-home --shell /usr/sbin/nologin specivo \
    && pip3 uninstall -y pip \
    && rm -rf /usr/local/lib/python3.14/ensurepip

WORKDIR /app
COPY --from=python-build /app /app
ENV PATH="/app/.venv/bin:$PATH"

# Frontend bundles from stage 1. Copied after the source, so a local
# specivo/static/dist can never win (.dockerignore also keeps it out).
COPY --from=frontend /build/specivo/static/dist /app/specivo/static/dist

# Entrypoint: fix data ownership and drop root if started as root, wait for
# DB, migrate, seed, bootstrap admin, then exec CMD. See scripts/entrypoint.sh.
COPY scripts/entrypoint.sh /entrypoint.sh
COPY scripts/healthcheck.py /usr/local/bin/specivo-healthcheck

# App files stay owned by root and read-only for the app user. The data
# directory stays with root too; the app owns only the subdirectories it
# writes to (the same layout the entrypoint sets up on a mounted directory,
# and what Docker copies into a new named volume). The app's private state
# (celery beat's schedule) is in its home. See scripts/entrypoint.sh.
RUN chmod 0755 /entrypoint.sh /usr/local/bin/specivo-healthcheck \
    && mkdir -p /app/data/attachments /app/data/avatars /app/data/models \
                /app/data/state /app/data/mail_in /app/data/logs/app \
                /home/specivo/.local/state/specivo \
    && chown "$SPECIVO_UID:$SPECIVO_GID" /app/data/attachments /app/data/avatars \
             /app/data/models /app/data/state /app/data/mail_in /app/data/logs/app \
    && chown -R "$SPECIVO_UID:$SPECIVO_GID" /home/specivo \
    && chmod 0700 /app/data/state /app/data/mail_in /home/specivo /home/specivo/.local/state/specivo
ENV SPECIVO_UID=$SPECIVO_UID \
    SPECIVO_GID=$SPECIVO_GID \
    HOME=/home/specivo \
    XDG_CACHE_HOME=/tmp/.cache \
    PYTHONDONTWRITEBYTECODE=1

EXPOSE 8000

USER $SPECIVO_UID:$SPECIVO_GID

# Probes /health/ when the container runs the web app; passes for the Celery
# containers, which serve no HTTP. See scripts/healthcheck.py.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["specivo-healthcheck"]

ENTRYPOINT ["/entrypoint.sh"]
# On SIGTERM, requests still running after 5 s (open WebSockets and MCP streams among them) are
# cancelled, so the shutdown runs (their audit rows get a 3 s grace) before Docker's stop timeout.
# --http: an answer left unfinished (a recording cut for reading too slowly) resets its connection
# instead of waiting for the reader to drain it (specivo/core/http_protocol.py).
CMD ["uvicorn", "specivo.main:app", "--host", "0.0.0.0", "--port", "8000", "--ws-max-size", "65536", "--timeout-graceful-shutdown", "5", "--http", "specivo.core.http_protocol:AbortingHttpToolsProtocol"]


# Only celery-media needs the distro's ffprobe, which Debian ships in ffmpeg. Each run is
# sandboxed with prlimit (util-linux) and seccomp (libseccomp2, through ctypes): both are in
# the base image already, named here so the media image never loses them.
FROM runtime AS media
USER root
RUN apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends ffmpeg libseccomp2 util-linux \
    && rm -rf /var/lib/apt/lists/*
USER $SPECIVO_UID:$SPECIVO_GID

# An untargeted build produces the API and general worker image.
FROM runtime AS app
