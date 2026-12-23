"""MQTT publisher tests: payloads, topics, HA discovery, disabled no-op, fake aiomqtt."""

import json
import re
import sys
import types
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from helpers import DEFAULT_WHEN, make_measurement

from microlife_sync.config import MqttConfig
from microlife_sync.mqtt import MqttPublisher, ha_discovery_configs, measurement_payload
from microlife_sync.protocol import RecordLayout

CONFIG = MqttConfig(
    broker="broker.example",
    port=1884,
    topic_prefix="bp",
    username="user",
    password="secret",
    qos=2,
    retain=True,
    client_id="test-client",
)


@pytest.fixture
def fake_aiomqtt(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Install a stub ``aiomqtt`` module; the dict collects client observations."""
    calls: list[dict[str, Any]] = []
    module = types.ModuleType("aiomqtt")

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.published: list[tuple[str, str, int, bool]] = []
            calls.append({"client": self, "kwargs": kwargs})
            if kwargs.get("hostname") == "unreachable":
                raise RuntimeError("connect failed")

        async def __aenter__(self) -> "Client":
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def publish(
            self, topic: str, payload: str, qos: int = 0, retain: bool = False
        ) -> None:
            self.published.append((topic, payload, qos, retain))

    module.Client = Client
    monkeypatch.setitem(sys.modules, "aiomqtt", module)
    yield calls


DOWN = replace(CONFIG, broker="unreachable")


# --- payload ----------------------------------------------------------------------------


def test_measurement_payload_fields() -> None:
    m = make_measurement(135, 88, 72, DEFAULT_WHEN, flag=0x80, user_slot=1)
    payload = measurement_payload(
        m,
        device_mac="AA:BB:CC:DD:EE:FF",
        device_name="BP B6",
        synced_at="2026-01-01T00:00:00+00:00",
    )
    assert payload == {
        "device": "BP B6",
        "mac": "AA:BB:CC:DD:EE:FF",
        "measured_at": DEFAULT_WHEN.astimezone().isoformat(),
        "user_slot": 1,
        "user": None,
        "systolic": 135,
        "diastolic": 88,
        "pulse": 72,
        "afib": None,
        "ihb": None,
        "mam": None,
        "flag": 0x80,
        "layout": "a6",
        "raw_hex": m.raw.hex(),
        "synced_at": "2026-01-01T00:00:00+00:00",
    }
    json.dumps(payload)  # must be serializable


def test_measurement_payload_measured_at_is_timezone_aware() -> None:
    # Live HA showed 'unavailable' for the naive ISO state; the payload must
    # carry an explicit UTC offset on every runner timezone.
    payload = measurement_payload(make_measurement(), device_mac="AA")
    measured_at = payload["measured_at"]
    assert isinstance(measured_at, str)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}", measured_at)


def test_measurement_payload_symbol_passthrough() -> None:
    m = make_measurement(140, 92, 79, DEFAULT_WHEN, flag=0xF8, mam=True, afib=True, ihb=True)
    payload = measurement_payload(m, device_mac="AA")
    assert (payload["afib"], payload["ihb"], payload["mam"]) == (True, True, True)


def test_measurement_payload_slot_argument_wins() -> None:
    m = make_measurement(user_slot=1)
    assert measurement_payload(m, device_mac="AA", user_slot=2)["user_slot"] == 2
    assert measurement_payload(m, device_mac="AA")["user_slot"] == 1


def test_measurement_payload_user_name() -> None:
    m = make_measurement(user_slot=2)
    assert measurement_payload(m, device_mac="AA", user_name="Anna")["user"] == "Anna"
    assert measurement_payload(m, device_mac="AA")["user"] is None


def test_measurement_payload_defaults() -> None:
    payload = measurement_payload(make_measurement(when=None), device_mac="AA")
    assert payload["measured_at"] is None
    assert payload["user_slot"] is None
    assert payload["device"] is None
    assert payload["synced_at"]  # auto timestamp


def test_measurement_payload_keeps_layout_value() -> None:
    m = make_measurement(layout=RecordLayout.BP3GY, raw=b"\x01" * 8)
    assert measurement_payload(m, device_mac="AA")["layout"] == "bp3gy"


# --- topics ------------------------------------------------------------------------------


def test_topic_slugs() -> None:
    publisher = MqttPublisher(CONFIG)
    assert publisher.topic_measurement("AA:BB:CC:DD:EE:FF") == "bp/aabbccddeeff/measurement"
    assert publisher.topic_availability("AA:BB:CC:DD:EE:FF") == "bp/aabbccddeeff"
    assert publisher.topic_availability() == "bp/availability"


def test_topic_defaults_without_config() -> None:
    publisher = MqttPublisher(None)
    assert publisher.topic_measurement("aa:bb") == "microlife/aabb/measurement"
    assert publisher.topic_availability() == "microlife/availability"


# --- disabled publisher ---------------------------------------------------------------------


async def test_disabled_publisher_is_noop() -> None:
    publisher = MqttPublisher(None)
    assert publisher.enabled is False
    assert await publisher.publish_measurements("AA:BB", [make_measurement()]) == 0
    assert await publisher.publish_availability("AA:BB", True) is None


async def test_enabled_publisher_with_empty_list_does_not_connect(fake_aiomqtt: list) -> None:
    publisher = MqttPublisher(CONFIG)
    assert publisher.enabled is True
    assert await publisher.publish_measurements("AA:BB", []) == 0
    assert fake_aiomqtt == []  # no client was ever constructed


# --- publishing ------------------------------------------------------------------------------


async def test_publish_measurements_uses_fake_broker(fake_aiomqtt: list) -> None:
    publisher = MqttPublisher(CONFIG)
    measurements = [make_measurement(120, 80, 70), make_measurement(121, 81, 71)]
    published = await publisher.publish_measurements(
        "aa:bb:cc:dd:ee:ff", measurements, device_name="BP B6", user_slot=2
    )
    assert published == 2
    assert len(fake_aiomqtt) == 1
    kwargs = fake_aiomqtt[0]["kwargs"]
    assert kwargs == {
        "hostname": "broker.example",
        "port": 1884,
        "username": "user",
        "password": "secret",
        "identifier": "test-client",
    }
    client = fake_aiomqtt[0]["client"]
    assert len(client.published) == 2
    topic, payload, qos, retain = client.published[0]
    assert topic == "bp/aabbccddeeff/measurement"
    assert (qos, retain) == (2, True)
    decoded = json.loads(payload)
    assert decoded["systolic"] == 120
    assert decoded["user_slot"] == 2
    assert decoded["device"] == "BP B6"
    assert json.loads(client.published[1][1])["systolic"] == 121


async def test_availability_publishes_retained(fake_aiomqtt: list) -> None:
    publisher = MqttPublisher(CONFIG)
    await publisher.publish_availability("AA:BB:CC:DD:EE:FF", True)
    await publisher.publish_availability(None, False)
    # Each call opens its own connection (the publisher is deliberately stateless).
    assert len(fake_aiomqtt) == 2
    assert fake_aiomqtt[0]["client"].published == [("bp/aabbccddeeff", "online", 1, True)]
    assert fake_aiomqtt[1]["client"].published == [("bp/availability", "offline", 1, True)]


async def test_availability_failure_never_raises(
    fake_aiomqtt: list, caplog: pytest.LogCaptureFixture
) -> None:
    publisher = MqttPublisher(DOWN)
    with caplog.at_level("WARNING", logger="microlife_sync.mqtt"):
        await publisher.publish_availability("AA:BB", True)
    assert "availability publish failed" in caplog.text


async def test_publish_failure_propagates_to_caller(fake_aiomqtt: list) -> None:
    # Unlike availability, a measurement publish failure is a real error the
    # daemon loop reports (it does not silently drop data).
    publisher = MqttPublisher(DOWN)
    with pytest.raises(RuntimeError, match="connect failed"):
        await publisher.publish_measurements("AA:BB", [make_measurement()])


# --- Home Assistant discovery --------------------------------------------------------------


def test_ha_discovery_configs_shape() -> None:
    configs = ha_discovery_configs(
        "aabbccddeeff",
        state_topic="bp/aabbccddeeff/measurement",
        availability_topic="bp/aabbccddeeff",
        device_name="BP B6",
    )
    assert [topic for topic, _ in configs] == [
        f"homeassistant/sensor/aabbccddeeff/{suffix}/config"
        for suffix in ("systolic", "diastolic", "pulse", "measured_at", "user")
    ] + [
        f"homeassistant/binary_sensor/aabbccddeeff/{suffix}/config"
        for suffix in ("afib", "ihb", "mam")
    ]
    by_suffix = {topic.split("/")[-2]: payload for topic, payload in configs}
    systolic = by_suffix["systolic"]
    assert systolic["unique_id"] == "aabbccddeeff_systolic"
    assert systolic["object_id"] == "aabbccddeeff_systolic"
    assert systolic["state_topic"] == "bp/aabbccddeeff/measurement"
    assert systolic["value_template"] == "{{ value_json.systolic }}"
    assert systolic["unit_of_measurement"] == "mmHg"
    assert systolic["state_class"] == "measurement"
    assert systolic["availability_topic"] == "bp/aabbccddeeff"
    assert systolic["payload_available"] == "online"
    assert systolic["payload_not_available"] == "offline"
    assert systolic["device"] == {
        "identifiers": ["microlife_aabbccddeeff"],
        "name": "BP B6",
        "manufacturer": "Microlife",
    }
    for key in ("user_slot", "afib", "ihb", "mam"):
        assert key in systolic["json_attributes_template"]
    timestamp = by_suffix["measured_at"]
    assert timestamp["value_template"] == "{{ value_json.measured_at }}"
    assert timestamp["device_class"] == "timestamp"
    assert "unit_of_measurement" not in timestamp
    assert "state_class" not in timestamp
    assert by_suffix["pulse"]["unit_of_measurement"] == "bpm"
    user = by_suffix["user"]
    assert user["value_template"] == ("{{ value_json.user or value_json.user_slot or 'unknown' }}")
    assert user["icon"] == "mdi:account"
    afib = by_suffix["afib"]
    assert afib["unique_id"] == "aabbccddeeff_afib"
    assert afib["state_topic"] == "bp/aabbccddeeff/measurement"
    assert afib["availability_topic"] == "bp/aabbccddeeff"
    assert afib["value_template"] == "{{ 'ON' if value_json.afib else 'OFF' }}"
    assert afib["payload_on"] == "ON"
    assert afib["payload_off"] == "OFF"
    assert afib["device_class"] == "problem"
    assert "unit_of_measurement" not in afib
    assert by_suffix["ihb"]["device_class"] == "problem"
    assert "device_class" not in by_suffix["mam"]
    json.dumps([payload for _, payload in configs])  # must be serializable


def test_ha_discovery_device_name_default() -> None:
    (_topic, payload) = ha_discovery_configs("aa", state_topic="t", availability_topic="t/avail")[0]
    assert payload["device"]["name"] == "Microlife BP monitor"


async def test_publish_measurements_with_ha_discovery(fake_aiomqtt: list) -> None:
    config = replace(CONFIG, ha_discovery=True, ha_discovery_prefix="ha", retain=False)
    publisher = MqttPublisher(config)
    published = await publisher.publish_measurements(
        "aa:bb:cc:dd:ee:ff",
        [make_measurement(120, 80, 70)],
        device_name="BP B6",
        user_name="Anna",
    )
    assert published == 1
    assert len(fake_aiomqtt) == 1  # discovery piggybacks on the same connection
    client = fake_aiomqtt[0]["client"]
    discovery = [
        entry
        for entry in client.published
        if entry[0].startswith(("ha/sensor/", "ha/binary_sensor/"))
    ]
    assert len(discovery) == 8
    # Discovery configs are always retained, even when measurements are not.
    assert all(retain is True for _, _, _, retain in discovery)
    assert [topic for topic, _, _, _ in discovery] == [
        f"ha/sensor/aabbccddeeff/{suffix}/config"
        for suffix in ("systolic", "diastolic", "pulse", "measured_at", "user")
    ] + [f"ha/binary_sensor/aabbccddeeff/{suffix}/config" for suffix in ("afib", "ihb", "mam")]
    disc_payload = json.loads(discovery[0][1])
    assert disc_payload["state_topic"] == "bp/aabbccddeeff/measurement"
    assert disc_payload["availability_topic"] == "bp/aabbccddeeff"
    measurements = [entry for entry in client.published if not entry[0].startswith("ha/")]
    assert len(measurements) == 1
    assert measurements[0][0] == "bp/aabbccddeeff/measurement"
    assert measurements[0][3] is False  # config.retain = False
    assert json.loads(measurements[0][1])["systolic"] == 120
    assert json.loads(measurements[0][1])["user"] == "Anna"


async def test_ha_discovery_off_by_default(fake_aiomqtt: list) -> None:
    publisher = MqttPublisher(CONFIG)
    await publisher.publish_measurements("aa:bb:cc:dd:ee:ff", [make_measurement()])
    client = fake_aiomqtt[0]["client"]
    topics = [topic for topic, _, _, _ in client.published]
    assert not any(topic.startswith("homeassistant/") for topic in topics)
