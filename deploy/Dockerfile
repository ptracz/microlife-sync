# syntax=docker/dockerfile:1
# Microlife BP auto-sync — multi-arch image (linux/amd64, linux/arm64, linux/arm/v7).
# Build from the repository root:  docker build -f deploy/Dockerfile .
# All runtime dependencies ship as wheels (bleak/dbus-fast, tenacity, aiomqtt),
# so no compile stage is needed — even on a Pi 3.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# BLE reaches the host's BlueZ through the mounted D-Bus system-bus socket
# (see docker-compose.yml); no privileged HCI access is required.
RUN useradd --create-home --shell /usr/sbin/nologin --uid 900 microlife \
    && mkdir -p /var/lib/microlife-sync \
    && chown microlife:microlife /var/lib/microlife-sync

WORKDIR /app

# Package metadata first for better layer caching. Drop the [mqtt] extra if
# you do not publish to MQTT (aiomqtt is otherwise never imported).
COPY pyproject.toml README.md LICENSE ./
COPY microlife_sync/ ./microlife_sync/
RUN pip install ".[mqtt]"

USER microlife

# SQLite database + CSV/JSON exports live here (mount a volume).
VOLUME /var/lib/microlife-sync

CMD ["microlife-sync", "daemon"]