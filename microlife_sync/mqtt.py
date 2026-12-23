"""Optional MQTT publisher.

``aiomqtt`` is imported lazily so the core application never requires it: the
publisher is a no-op unless a ``[mqtt]`` section exists in the configuration.
Each new measurement is published as one JSON document; a retained availability
topic signals daemon liveness. With ``ha_discovery`` enabled, retained Home
Assistant discovery configs are published alongside the measurements, so the
monitor's sensors appear in HA automatically.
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
    user_name: str | None = None,
    synced_at: str | None = None,
) -> dict[str, Any]:
    """Build the JSON payload for one measurement (pure, unit-testable)."""
    slot = user_slot if user_slot is not None else measurement.user_slot
    return {
        "device": device_name,
        "mac": device_mac,
        # Timezone-aware ISO 8601: HA's timestamp device_class rejected
        # space-separated states ("unknown") and showed "unavailable" for a
        # naive T-separated state on a live instance. The monitor reports naive
        # local wall time; attaching the system zone makes the instant
        # unambiguous (the container inherits the host's /etc/localtime).
        "measured_at": (
            measurement.measured_at.astimezone().isoformat() if measurement.measured_at else None
        ),
        "user_slot": slot,
        "user": user_name,
        "systolic": measurement.systolic,
        "diastolic": measurement.diastolic,
        "pulse": measurement.pulse,
        "afib": measurement.afib,
        "ihb": measurement.ihb,
        "mam": measurement.mam,
        "flag": measurement.flag,
        "layout": measurement.layout.value,
        "raw_hex": measurement.raw.hex(),
        "synced_at": synced_at or datetime.now(UTC).isoformat(timespec="seconds"),
    }


def ha_discovery_configs(
    slug: str,
    *,
    state_topic: str,
    availability_topic: str,
    device_name: str | None = None,
    discovery_prefix: str = "homeassistant",
) -> list[tuple[str, dict[str, Any]]]:
    """Build Home Assistant MQTT discovery configs (pure, unit-testable).

    One retained config per entity makes HA create the entities automatically:
    sensors for systolic, diastolic, pulse, measured_at and the user, plus
    binary sensors for the AFib, irregular-heartbeat (IHB) and MAM (Microlife
    Average Mode) flags. Every entity reads the same measurement JSON via
    ``value_template``; the publisher's retained availability topic drives
    each entity's availability, and the user slot and health flags also
    travel as sensor attributes.
    """
    device = {
        "identifiers": [f"microlife_{slug}"],
        "name": device_name or "Microlife BP monitor",
        "manufacturer": "Microlife",
    }
    attributes = (
        "{{ {'user_slot': value_json.user_slot, 'afib': value_json.afib,"
        " 'ihb': value_json.ihb, 'mam': value_json.mam} }}"
    )

    def entity(
        kind: str, suffix: str, name: str, template: str, **extra: object
    ) -> tuple[str, dict[str, Any]]:
        payload: dict[str, Any] = {
            "name": name,
            "unique_id": f"{slug}_{suffix}",
            "object_id": f"{slug}_{suffix}",
            "state_topic": state_topic,
            "value_template": template,
            "availability_topic": availability_topic,
            "payload_available": "online",
            "payload_not_available": "offline",
            "device": device,
            **extra,
        }
        return f"{discovery_prefix}/{kind}/{slug}/{suffix}/config", payload

    on_off = {"payload_on": "ON", "payload_off": "OFF"}
    return [
        entity(
            "sensor",
            "systolic",
            "Systolic",
            "{{ value_json.systolic }}",
            unit_of_measurement="mmHg",
            state_class="measurement",
            json_attributes_template=attributes,
        ),
        entity(
            "sensor",
            "diastolic",
            "Diastolic",
            "{{ value_json.diastolic }}",
            unit_of_measurement="mmHg",
            state_class="measurement",
            json_attributes_template=attributes,
        ),
        entity(
            "sensor",
            "pulse",
            "Pulse",
            "{{ value_json.pulse }}",
            unit_of_measurement="bpm",
            state_class="measurement",
            json_attributes_template=attributes,
        ),
        entity(
            "sensor",
            "measured_at",
            "Measured at",
            "{{ value_json.measured_at }}",
            device_class="timestamp",
            json_attributes_template=attributes,
        ),
        entity(
            "sensor",
            "user",
            "User",
            "{{ value_json.user or value_json.user_slot or 'unknown' }}",
            icon="mdi:account",
        ),
        entity(
            "binary_sensor",
            "afib",
            "AFib",
            "{{ 'ON' if value_json.afib else 'OFF' }}",
            device_class="problem",
            **on_off,
        ),
        entity(
            "binary_sensor",
            "ihb",
            "Irregular heartbeat",
            "{{ 'ON' if value_json.ihb else 'OFF' }}",
            device_class="problem",
            **on_off,
        ),
        entity(
            "binary_sensor",
            "mam",
            "MAM",
            "{{ 'ON' if value_json.mam else 'OFF' }}",
            **on_off,
        ),
    ]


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
        user_name: str | None = None,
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
            if config.ha_discovery:
                for disc_topic, disc_payload in ha_discovery_configs(
                    self._slug(device_mac),
                    state_topic=topic,
                    availability_topic=self.topic_availability(device_mac),
                    device_name=device_name,
                    discovery_prefix=config.ha_discovery_prefix,
                ):
                    # Always retained (unlike measurements): HA re-reads discovery
                    # configs when it starts, and republishing an identical config
                    # is a no-op, so this doubles as self-healing.
                    await client.publish(
                        disc_topic,
                        json.dumps(disc_payload, ensure_ascii=False),
                        qos=config.qos,
                        retain=True,
                    )
                LOGGER.debug("published HA discovery config for %s", device_mac)
            for measurement in measurements:
                payload = measurement_payload(
                    measurement,
                    device_mac=device_mac,
                    device_name=device_name,
                    user_slot=user_slot,
                    user_name=user_name,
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
