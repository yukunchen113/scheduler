# Digest-pinned Python 3.10 slim base image (S09)
FROM python:3.10-slim@sha256:6ff506466f8b1e981719b468cc0023b8ef000b983cdec0eafe119d01f379e31d

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install pinned runtime dependencies only (no dev tools)
COPY docker/requirements.lock ./
RUN pip install --no-cache-dir --no-deps --require-hashes -r requirements.lock \
    && rm -f requirements.lock

COPY setup.py ./
COPY plex ./plex
RUN pip install --no-cache-dir --no-deps .

# Dedicated non-root user (UID 10001)
RUN useradd --create-home --home-dir /home/plex --uid 10001 --shell /usr/sbin/nologin plex \
    && mkdir -p /data/daily /data/routines /var/log/plex-audit /var/lib/plex-tokens /app/cache_files/calendar \
    && chown -R plex:plex /home/plex /data /var/log/plex-audit /var/lib/plex-tokens /app/cache_files

USER 10001:10001
