FROM python:3.14-slim

ARG APP_VERSION=1.0
ARG VCS_REF=unknown

LABEL org.opencontainers.image.title="XarAC" \
      org.opencontainers.image.description="Linux-native web Amateur Radio digital console driving xara TCP modem and Hamlib rigctld" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.licenses="GPL-3.0-or-later"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    XARAC_DATA_DIR=/data \
    WEB_HOST=0.0.0.0 \
    WEB_PORT=8080

WORKDIR /app

RUN groupadd -g 10001 appgroup && \
    useradd -u 10001 -g appgroup -m -s /usr/sbin/nologin appuser

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt && \
    mkdir -p /data/files /data/bbs /data/qsl && \
    chown -R appuser:appgroup /app /data

COPY --chown=appuser:appgroup src /app/src
COPY --chown=appuser:appgroup ui /app/ui
COPY --chown=appuser:appgroup pyproject.toml /app/pyproject.toml

USER 10001:10001

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python3", "-m", "xarac.healthcheck"]

CMD ["python3", "-m", "xarac"]
