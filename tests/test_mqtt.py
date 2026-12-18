"""MQTT publisher tests: payloads, topics, no-op when disabled, fake aiomqtt."""

import json
import sys
import types
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from helpers import DEFAULT_WHEN, make_measurement

from microlife_sync.config import MqttConfig
from microlife_sync.mqtt import MqttPublisher, measurement_payload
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
        "measured_at": "2026-03-15 09:30:00",
        "user_slot": 1,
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


def test_measurement_payload_symbol_passthrough() -> None:
    m = make_measurement(140, 92, 79, DEFAULT_WHEN, flag=0xF8, mam=True, afib=True, ihb=True)
    payload = measurement_payload(m, device_mac="AA")
    assert (payload["afib"], payload["ihb"], payload["mam"]) == (True, True, True)


def test_measurement_payload_slot_argument_wins() -> None:
    m = make_measurement(user_slot=1)
    assert measurement_payload(m, device_mac="AA", user_slot=2)["user_slot"] == 2
    assert measurement_payload(m, device_mac="AA")["user_slot"] == 1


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
