# Multi-stage Dockerfile for FFBB Data Client API & Web Server
FROM python:3.12-slim AS builder

WORKDIR /app
ARG FFBB_DATA_CLIENT_VERSION=""

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    git \
    && rm -rf /var/lib/apt/lists/*

COPY . .

RUN pip install --no-cache-dir --upgrade pip setuptools wheel && \
    if [ -z "${FFBB_DATA_CLIENT_VERSION:-}" ] && [ -d .git ]; then \
      git fetch --tags --unshallow 2>/dev/null || git fetch --tags 2>/dev/null || true; \
    fi && \
    if [ -n "${FFBB_DATA_CLIENT_VERSION:-}" ]; then \
      export SETUPTOOLS_SCM_PRETEND_VERSION_FOR_FFBB_DATA_CLIENT="${FFBB_DATA_CLIENT_VERSION}"; \
    fi && \
    pip install --no-cache-dir ".[server]"

FROM python:3.12-slim AS runner

WORKDIR /app

RUN apt-get update && \
    apt-get upgrade -y --no-install-recommends && \
    rm -rf /var/lib/apt/lists/*

COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin
COPY --from=builder /app/data/logos /app/data/logos
COPY --from=builder /app/website /app/website

RUN pip uninstall -y setuptools wheel pip && \
    rm -rf /usr/local/lib/python3.12/site-packages/setuptools* /usr/local/lib/python3.12/site-packages/pip* /usr/local/lib/python3.12/ensurepip && \
    find /usr /var /root -iname "*setuptools*" -prune -exec rm -rf {} + && \
    groupadd --gid 10001 appuser && \
    useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin appuser && \
    mkdir -p /app/data/archive /app/data/logos-national /app/.cache && \
    chown -R appuser:appuser /app/data /app/.cache

ENV PYTHONUNBUFFERED=1
ENV PORT=8000
ENV HOST=0.0.0.0
ENV FFBB_ENABLE_DIRECTUS="1"
ENV REQUIRE_EGRESS_PROXY="0"
# Budget Directus réparti entre les 2 workers uvicorn par défaut (total conteneur : 3 req/s, burst 2, concurrence 2)
ENV FFBB_MAX_RPS="1.5"
ENV FFBB_MAX_BURST="1"
ENV FFBB_MAX_CONCURRENCY="1"

LABEL org.opencontainers.image.source="https://github.com/nickdesi/ffbb-data-client" \
      org.opencontainers.image.description="FFBB Data Client FastAPI REST Server" \
      org.opencontainers.image.licenses="Apache-2.0"

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

CMD ["uvicorn", "ffbb_data_client.api:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2", "--limit-max-requests", "5000", "--limit-max-requests-jitter", "500"]
