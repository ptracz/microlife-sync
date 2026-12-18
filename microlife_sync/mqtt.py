"""Optional MQTT publisher.

``aiomqtt`` is imported lazily so the core application never requires it: the
publisher is a no-op unless a ``[mqtt]`` section exists in the configuration.
Each new measurement is published as one JSON document; a retained availability
topic signals daemon liveness.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from .config import MqttConfig
from .protocol import Measurement

LOGGER = logging.getLogger(__name__)


def measurement_payload(
    measurement: Measurement,
    *,
    device_mac: str,
    device_name: str | None = None,
    user_slot: int | None = None,
    synced_at: str | None = None,
) -> dict[str, Any]:
    """Build the JSON payload for one measurement (pure, unit-testable)."""
    slot = user_slot if user_slot is not None else measurement.user_slot
    return {
        "device": device_name,
        "mac": device_mac,
        "measured_at": measurement.measured_at.isoformat(sep=" ")
        if measurement.measured_at
        else None,
        "user_slot": slot,
        "systolic": measurement.systolic,
        "diastolic": measurement.diastolic,
        "pulse": measurement.pulse,
        "afib": None,  # decoded once flag semantics are confirmed (Phase 4)
        "ihb": None,
        "flag": measurement.flag,
        "layout": measurement.layout.value,
        "raw_hex": measurement.raw.hex(),
        "synced_at": synced_at or datetime.now(UTC).isoformat(timespec="seconds"),
    }


class MqttPublisher:
    """Publishes measurements and availability; disabled when unconfigured."""

    def __init__(self, config: MqttConfig | None) -> None:
        self._config = config

    @property
    def enabled(self) -> bool:
        return self._config is not None

    @staticmethod
    def _slug(device_mac: str) -> str:
        return device_mac.replace(":", "").lower()

    def topic_measurement(self, device_mac: str) -> str:
        prefix = self._config.topic_prefix if self._config else "microlife"
        return f"{prefix}/{self._slug(device_mac)}/measurement"

    def topic_availability(self, device_mac: str | None = None) -> str:
        prefix = self._config.topic_prefix if self._config else "microlife"
        slug = self._slug(device_mac) if device_mac else "availability"
        return f"{prefix}/{slug}"

    async def publish_measurements(
        self,
        device_mac: str,
        measurements: Sequence[Measurement],
        *,
        device_name: str | None = None,
        user_slot: int | None = None,
    ) -> int:
        """Publish one JSON message per measurement; returns the count published."""
        config = self._config
        if config is None or not measurements:
            return 0
        topic = self.topic_measurement(device_mac)
        import aiomqtt  # lazy: optional dependency

        async with aiomqtt.Client(
            hostname=config.broker,
            port=config.port,
            username=config.username,
            password=config.password,
            identifier=config.client_id,
        ) as client:
            for measurement in measurements:
                payload = measurement_payload(
                    measurement,
                    device_mac=device_mac,
                    device_name=device_name,
                    user_slot=user_slot,
                )
                await client.publish(
                    topic,
                    json.dumps(payload, ensure_ascii=False),
                    qos=config.qos,
                    retain=config.retain,
                )
        LOGGER.info("published %d measurement(s) to %s", len(measurements), topic)
        return len(measurements)

    async def publish_availability(self, device_mac: str | None, online: bool) -> None:
        """Retained online/offline presence message; best effort, never raises."""
        config = self._config
        if config is None:
            return
        topic = self.topic_availability(device_mac)
        try:
            import aiomqtt  # lazy: optional dependency

            async with aiomqtt.Client(
                hostname=config.broker,
                port=config.port,
                username=config.username,
                password=config.password,
                identifier=config.client_id,
            ) as client:
                await client.publish(
                    topic,
                    "online" if online else "offline",
                    qos=1,
                    retain=True,
                )
        except Exception as error:  # presence must never break the daemon
            LOGGER.warning("availability publish failed: %s", error)
