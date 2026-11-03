# Adult Media Manager Docker Container

# ── Stage 1: the same pinned ffmpeg the deb/rpm/AppImage builds already ship ──
# Debian's `ffmpeg` package drags in 205 packages / ~445 MB installed — libllvm19,
# mesa, Qt, flite and the rest of the desktop graphics stack — none of which a
# `-codec copy` remux or a JPEG thumbnail touches. BtbN's GPL build is two binaries
# with every codec linked in (they need only glibc 2.28+ and libgcc_s, which the
# base image has) and is the EXACT build prepare-build.sh bundles into the native
# packages, so all four targets run byte-identical ffmpeg.
#
# BtbN publishes a build every day and keeps each month's last one for about two
# years; the pin is always a month-end build, so it stays downloadable. It replaced
# johnvansickle's 7.0.2, whose ffprobe crashed reading MPEG-TS.
FROM debian:trixie-slim AS ffmpeg
ARG TARGETARCH
RUN apt-get update && \
    apt-get install -y --no-install-recommends ca-certificates curl xz-utils && \
    rm -rf /var/lib/apt/lists/*
# The SAME pins as prepare-build.sh — keep them in step (tools/ffmpeg-pin-check.py).
ARG FFMPEG_RELEASE=autobuild-2026-10-31-12-59
ARG FFMPEG_BUILD=ffmpeg-n8.1.3-27-g8dca1586f4
ARG FFMPEG_BRANCH=8.1
RUN set -eu; \
    case "$TARGETARCH" in \
      amd64) NAME=linux64;    SHA=41e9c565594c390622cf968d82fa4135d9e9a11d06c1515644288cbc844e3380 ;; \
      arm64) NAME=linuxarm64; SHA=a08c0ee6e1c4e02139344b303002dcc7c37cf125d639f1fbd15dabee40fcb525 ;; \
      *) echo "unsupported TARGETARCH: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    asset="${FFMPEG_BUILD}-${NAME}-gpl-${FFMPEG_BRANCH}"; \
    curl -fL --retry 3 -o /tmp/ff.tar.xz \
        "https://github.com/BtbN/FFmpeg-Builds/releases/download/${FFMPEG_RELEASE}/${asset}.tar.xz"; \
    echo "$SHA  /tmp/ff.tar.xz" | sha256sum -c -; \
    mkdir -p /ff; \
    tar -xJf /tmp/ff.tar.xz -C /ff --strip-components=2 "${asset}/bin/ffmpeg" "${asset}/bin/ffprobe"

# ── Stage 2: the application image ───────────────────────────────────────────
FROM python:3.11-slim

# Single version source for the image: the ARG default feeds the LABEL AND the
# runtime ENV (read by app.main._resolve_app_version + docker-entrypoint.sh), so a
# release bump changes ONE line here. Keep it in sync with package.json's version.
ARG AMM_VERSION=1.13.0

LABEL maintainer="Adult Media Manager <app@adultmediamanager.local>"
LABEL description="Adult media metadata organizer with TPDB integration"
LABEL version="${AMM_VERSION}"

# Set environment variables
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    AMM_HOST=0.0.0.0 \
    AMM_PORT=8887 \
    PUID=1000 \
    PGID=1000 \
    DATA_DIR=/data \
    AMM_VERSION=${AMM_VERSION}

# Install system dependencies.
# `upgrade` applies the base image's outstanding security updates — python:3.11-slim
# is rebuilt on its own cadence, so without this the image ships whatever CVEs were
# open the day that tag was cut (trivy caught the util-linux family this way).
RUN apt-get update && \
    apt-get upgrade -y && \
    apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        gosu \
        mkvtoolnix \
        atomicparsley \
    && rm -rf /var/lib/apt/lists/*

# ffmpeg/ffprobe from stage 1 rather than apt (see the note there). They land on
# PATH, which is all app/core/tools.py needs — it resolves the bare command name
# unless AMM_FFMPEG / AMM_FFPROBE override it, so no app code changes.
COPY --from=ffmpeg /ff/ffmpeg /ff/ffprobe /usr/local/bin/

# Create application directory
WORKDIR /app

# Copy the dependency files first for better layer caching. requirements.lock is
# the authoritative one (exact versions + sha256 for the whole transitive tree);
# requirements.txt ships too so the image documents its own direct deps.
COPY requirements.txt requirements.lock ./

# Install Python dependencies — REPRODUCIBLE (F5).
# --require-hashes makes pip refuse anything whose sha256 is not in the lock, so
# a rebuilt image contains a byte-identical dependency set and a compromised or
# merely newer upstream release can never enter a build silently. The same lock
# feeds the deb/rpm/AppImage bundle via prepare-build.sh, so all four targets
# ship one dependency set. Verified to resolve on cp311 x86_64 AND aarch64
# (this image is built multi-arch).
RUN pip install --no-cache-dir --require-hashes -r requirements.lock && \
    pip uninstall -y setuptools wheel
# setuptools/wheel are build-time only — nothing in requirements.lock imports them
# at runtime, and leaving them installed ships their CVEs (and setuptools' vendored
# jaraco.*) for no benefit. prepare-build.sh strips the same three from the native
# bundle, so all four targets now ship the same runtime-only dependency set.

# Copy application code
COPY app/ ./app/

# Record what this image ships (F24): each tool's version and checksum, and every
# Debian package. The base image and `apt-get upgrade` float on purpose, so this
# record — read back by /api/tools — is what traces a release to its contents.
COPY tools/build-manifest.py ./tools/
RUN python3 tools/build-manifest.py docker --output build-manifest.json && rm -rf tools

# Create non-root user and necessary directories
RUN groupadd -g 1000 amm && \
    useradd -u 1000 -g amm -s /bin/bash -m amm && \
    mkdir -p /data /media && \
    chown -R amm:amm /app /data /media

# Copy entrypoint script
COPY docker-entrypoint.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# Expose web UI port (matches AMM_PORT env var)
EXPOSE $AMM_PORT

# Health check - verify API is responding
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:${AMM_PORT}/api/health || exit 1

# Volume for persistent data
VOLUME ["/data", "/media"]

# Set entrypoint
ENTRYPOINT ["docker-entrypoint.sh"]

# Default command — port is read from AMM_PORT at runtime by docker-entrypoint.sh
CMD []
