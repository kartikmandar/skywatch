FROM python:3.12-slim-bookworm AS build

WORKDIR /build
COPY pyproject.toml INSTALL.md LICENSE THIRD_PARTY.md ./
COPY skywatch_app/ ./skywatch_app/
ARG SKYWATCH_BUILD_EXTRAS=web,radar,fits,push
# http-ece publishes a pure-Python source distribution. Keep native dependencies wheel-only.
RUN python -m venv /opt/skywatch \
    && /opt/skywatch/bin/pip install --disable-pip-version-check --no-cache-dir \
       --no-compile --only-binary=:all: --no-binary=http-ece ".[${SKYWATCH_BUILD_EXTRAS}]"

FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends libexpat1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 skywatch \
    && useradd --system --uid 10001 --gid skywatch \
       --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin skywatch \
    && install -d -o skywatch -g skywatch -m 0750 /data /data/profiles /data/sites

COPY --from=build /opt/skywatch /opt/skywatch
ENV PATH="/opt/skywatch/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    XDG_CACHE_HOME=/tmp/cache \
    MPLCONFIGDIR=/tmp/matplotlib
WORKDIR /app
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8080/healthz', timeout=2).close()"]
CMD ["skywatch", "serve", "--bind", "0.0.0.0", "--port", "8080", "--profiles-dir", "/data/profiles", "--data-dir", "/data"]
