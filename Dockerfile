# Autonomous Software Factory — hosted (docker-compose) contour, task 3.5.
#
# The image carries the engine + read-only UI only. Live executors that need
# bubblewrap / the credential proxy stay host-side (see docs/hosted-runtime.md):
# container isolation is not a replacement for the bwrap trust boundary.
#
# Multi-stage: wheels are built in `builder`; the final stage installs only
# the wheels, so the source tree is not duplicated under /app.
FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /src

# Explicit source copy (never COPY . .): the build context is filtered by
# .dockerignore as well, but the image must not depend on it alone.
COPY pyproject.toml VERSION README.md LICENSE ./
COPY factory ./factory
COPY scripts ./scripts

RUN pip wheel --no-cache-dir --wheel-dir /wheels ".[xlsx]"

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/home/factory \
    XDG_CACHE_HOME=/tmp/cache

LABEL org.opencontainers.image.title="autonomous-sw-factory" \
      org.opencontainers.image.description="Stage-gated AI coding factory kit: engine + read-only UI"

WORKDIR /app

COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl \
    && rm -rf /wheels

RUN groupadd --system --gid 10001 factory \
    && useradd --system --uid 10001 --gid factory \
       --home-dir /home/factory --create-home factory \
    && mkdir -p /data/runs /data/spans /data/cassettes /data/checkpoints \
    && chown -R factory:factory /data /home/factory

USER factory

EXPOSE 8420

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8420/health', timeout=3)" || exit 1

ENTRYPOINT ["factory"]
# 0.0.0.0 is the container-side bind Docker port publishing requires; the
# host side is published on 127.0.0.1 only (see docker-compose.yml). The UI
# server help says the same: never expose this port to the network directly.
CMD ["ui", "--host", "0.0.0.0", "--port", "8420", "--runs-dir", "/data/runs"]
