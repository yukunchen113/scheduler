# Standalone Security Platform Control, HTTP/SSE/WS & gRPC Gateway Container (hash-pinned S09)
FROM python:3.10-slim@sha256:6ff506466f8b1e981719b468cc0023b8ef000b983cdec0eafe119d01f379e31d

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir --no-deps --require-hashes -r requirements.lock
COPY control ./gateway_stack/control

RUN useradd --create-home --home-dir /home/platform --uid 10001 --shell /usr/sbin/nologin platform \
    && mkdir -p /var/lib/platform /var/log/platform \
    && chown -R platform:platform /home/platform /var/lib/platform /var/log/platform

USER 10001:10001
CMD ["python", "-m", "gateway_stack.control.server"]
