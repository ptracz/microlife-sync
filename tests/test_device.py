"""Device tests: pure filter helpers and the Session command/response exchange.

``Session`` is exercised against ``FakeClient`` (no BLE stack), so framing,
merged/split notifications, timeouts and the full command order are covered
deterministically. The thin ``BleakDevice`` radio layer is verified in Phase 0.
"""

import asyncio
from datetime import datetime

import pytest
from bleak.exc import BleakError
from helpers import (
    DEFAULT_WHEN,
    TEST_DEVICE,
    FakeClient,
    a6_frame,
    a6_record,
    ack_frame,
    bp3gy_frame,
    bp3gy_record,
    response_frame,
    user_id_frame,
)

from microlife_sync.config import DeviceConfig, ScanConfig
from microlife_sync.device import (
    BleakDevice,
    DeviceBusyError,
    DeviceError,
    DeviceTimeoutError,
    DiscoveredDevice,
    Session,
    UnsupportedServiceError,
    _is_user_id_response,
    _retryable,
    is_busy_error,
    matches_device,
)
from microlife_sync.protocol import (
    SERVICE_UUID,
    ProtocolError,
    RecordLayout,
    cmd_disconnect,
    cmd_get_measurements,
    cmd_get_user_id,
    cmd_set_clock,
)

FAST = ScanConfig(command_timeout=1.0, download_timeout=1.5, download_quiet_timeout=0.05)
QUICK_TIMEOUT = ScanConfig(command_timeout=0.15, download_timeout=0.25, download_quiet_timeout=0.05)


# --- pure helpers -------------------------------------------------------------------------


def test_is_busy_error_markers() -> None:
    assert is_busy_error(OSError("Connection refused")) is True
    assert is_busy_error(RuntimeError("org.bluez.Error.Busy")) is True
    assert is_busy_error(RuntimeError("device already connected")) is True
    assert is_busy_error(DeviceTimeoutError("timed out")) is False
    assert is_busy_error(RuntimeError("something else")) is False


def test_matches_device_pinned_mac_wins() -> None:
    cfg = DeviceConfig(mac="aa:bb:cc")
    assert matches_device("AA:BB:CC", None, [], cfg) is True
    # Even a perfect name match does not override the pinned MAC.
    assert matches_device("DD:EE:FF", "BP B6 Connect", [SERVICE_UUID], cfg) is False


def test_matches_device_by_service_uuid() -> None:
    cfg = DeviceConfig(name_prefix="")
    assert matches_device("X", None, [SERVICE_UUID], cfg) is True
    assert matches_device("X", None, ["fff0"], cfg) is True  # 16-bit form normalizes
    assert matches_device("X", None, ["180d"], cfg) is False


def test_matches_device_by_name_prefix() -> None:
    cfg = DeviceConfig()
    assert matches_device("X", "BP B6 Connect", [], cfg) is True
    assert matches_device("X", "bp b6", [], cfg) is True  # case-insensitive
    assert matches_device("X", "Other Device", [], cfg) is False
    assert matches_device("X", None, [], cfg) is False


def test_matches_device_empty_prefix_disables_name_matching() -> None:
    cfg = DeviceConfig(name_prefix="")
    assert matches_device("X", "BP B6 Connect", [], cfg) is False


def test_is_user_id_response_shape() -> None:
    assert _is_user_id_response(user_id_frame()) is True
    assert _is_user_id_response(ack_frame()) is False
    assert _is_user_id_response(a6_frame([a6_record()])) is False
    assert _is_user_id_response(bytes([0x4D, 0x3A, 0x00, 0x00])) is False


def test_retryable_classification() -> None:
    assert _retryable(DeviceBusyError("busy")) is False
    assert _retryable(UnsupportedServiceError("no fff0")) is False
    assert _retryable(DeviceTimeoutError("slow")) is True
    assert _retryable(DeviceError("generic")) is True
    assert _retryable(TimeoutError()) is True
    assert _retryable(OSError("link down")) is True
    assert _retryable(BleakError("bleak")) is True
    assert _retryable(ProtocolError("bad frame")) is False
    assert _retryable(ValueError("bug")) is False


async def test_bleak_device_close_is_noop() -> None:
    await BleakDevice(DeviceConfig(), ScanConfig()).close()


# --- Session: subscribe and clock -------------------------------------------------------------


async def test_session_subscribe_registers_callback() -> None:
    client = FakeClient()
    session = Session(client, scan_cfg=FAST)
    await session.subscribe()
    assert client.subscribed is True
    assert callable(client.callback)


async def test_session_set_clock_writes_frame_and_waits_for_ack() -> None:
    client = FakeClient()
    session = Session(client, scan_cfg=FAST)
    await session.subscribe()
    now = datetime(2026, 12, 11, 8, 30, 5)
    task = asyncio.create_task(session.set_clock(now))
    await client.wait_for_writes(1)
    client.deliver(ack_frame())
    await asyncio.wait_for(task, timeout=2)
    assert client.writes == [cmd_set_clock(now)]


async def test_session_set_clock_timeout() -> None:
    client = FakeClient()
    session = Session(client, scan_cfg=QUICK_TIMEOUT)
    with pytest.raises(DeviceTimeoutError, match="clock ack"):
        await session.set_clock(DEFAULT_WHEN)
    assert client.writes == [cmd_set_clock(DEFAULT_WHEN)]


# --- Session: measurement download ----------------------------------------------------------


async def test_session_get_measurements_split_across_chunks() -> None:
    client = FakeClient()
    session = Session(client, scan_cfg=FAST)
    frame = a6_frame([a6_record(120, 80, 70), a6_record(121, 81, 71)])
    await session.subscribe()
    task = asyncio.create_task(session.get_measurements())
    await client.wait_for_writes(1)
    client.deliver(frame[:9], frame[9:20], frame[20:])
    report = await asyncio.wait_for(task, timeout=3)
    assert len(report.measurements) == 2
    assert report.layout is RecordLayout.A6
    assert client.writes == [cmd_get_measurements()]


async def test_session_get_measurements_merged_with_ack() -> None:
    client = FakeClient()
    session = Session(client, scan_cfg=FAST)
    frame = a6_frame([a6_record()])
    await session.subscribe()
    task = asyncio.create_task(session.get_measurements())
    await client.wait_for_writes(1)
    client.deliver(ack_frame() + frame)  # one notification carrying both
    report = await asyncio.wait_for(task, timeout=3)
    assert len(report.measurements) == 1


async def test_session_get_measurements_merges_pages() -> None:
    client = FakeClient()
    session = Session(client, scan_cfg=FAST)
    page1 = a6_frame([a6_record(120, 80, 70)], count=2)
    await session.subscribe()
    page2 = a6_frame([a6_record(121, 81, 71)], count=2)
    task = asyncio.create_task(session.get_measurements())
    await client.wait_for_writes(1)
    client.deliver(page1, page2)
    report = await asyncio.wait_for(task, timeout=3)
    assert [m.systolic for m in report.measurements] == [120, 121]
    assert report.reported_count == 2
    assert report.complete is True
    assert len(report.raw_frames) == 2


async def test_session_get_measurements_skips_garbage_frames() -> None:
    client = FakeClient()
    session = Session(client, scan_cfg=FAST)
    garbage = response_frame(bytes([0x01, 0x02]))  # valid frame, unknown response
    good = a6_frame([a6_record(122, 82, 72)])
    await session.subscribe()
    task = asyncio.create_task(session.get_measurements())
    await client.wait_for_writes(1)
    client.deliver(garbage, good)
    report = await asyncio.wait_for(task, timeout=3)
    assert report.measurements[0].systolic == 122


async def test_session_get_measurements_timeout_without_response() -> None:
    client = FakeClient()
    session = Session(client, scan_cfg=QUICK_TIMEOUT)
    with pytest.raises(DeviceTimeoutError, match="no measurements response"):
        await session.get_measurements()


async def test_session_get_measurements_ack_only_is_timeout() -> None:
    client = FakeClient()
    session = Session(client, scan_cfg=QUICK_TIMEOUT)
    await session.subscribe()
    task = asyncio.create_task(session.get_measurements())
    await client.wait_for_writes(1)
    client.deliver(ack_frame())
    with pytest.raises(DeviceTimeoutError):
        await asyncio.wait_for(task, timeout=3)


async def test_session_get_measurements_forced_layout() -> None:
    client = FakeClient()
    session = Session(client, layout=RecordLayout.BP3GY, scan_cfg=FAST)
    frame = bp3gy_frame([bp3gy_record(123, 83, 73)])
    await session.subscribe()
    task = asyncio.create_task(session.get_measurements())
    await client.wait_for_writes(1)
    client.deliver(frame)
    report = await asyncio.wait_for(task, timeout=3)
    assert report.layout is RecordLayout.BP3GY
    assert report.measurements[0].systolic == 123


async def test_session_get_measurements_warns_on_incomplete(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("WARNING", logger="microlife_sync.device")
    client = FakeClient()
    session = Session(client, layout=RecordLayout.A6, scan_cfg=FAST)
    await session.subscribe()
    task = asyncio.create_task(session.get_measurements())
    await client.wait_for_writes(1)
    client.deliver(a6_frame([a6_record()], count=5))
    report = await asyncio.wait_for(task, timeout=3)
    assert report.complete is False
    assert "incomplete download" in caplog.text


# --- Session: user ids and teardown ------------------------------------------------------------


async def test_session_get_user_ids() -> None:
    client = FakeClient()
    session = Session(client, scan_cfg=FAST)
    await session.subscribe()
    task = asyncio.create_task(session.get_user_ids())
    await client.wait_for_writes(1)
    client.deliver(user_id_frame(2, b"Eva", b"Adam"))
    ids = await asyncio.wait_for(task, timeout=3)
    assert ids is not None
    assert ids.selected_slot == 2
    assert ids.names == {1: "Eva", 2: "Adam"}
    assert client.writes == [cmd_get_user_id()]


async def test_session_get_user_ids_timeout_returns_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = FakeClient()
    session = Session(client, scan_cfg=QUICK_TIMEOUT)
    with caplog.at_level("WARNING", logger="microlife_sync.device"):
        assert await session.get_user_ids() is None
    assert "continuing without user ids" in caplog.text


async def test_session_end_session_sends_disconnect() -> None:
    client = FakeClient()
    session = Session(client, scan_cfg=FAST)
    await session.end_session()
    assert client.writes == [cmd_disconnect()]


async def test_session_end_session_swallows_write_errors() -> None:
    class BrokenClient(FakeClient):
        async def write_gatt_char(
            self, _char_specifier: str, data: bytes, response: bool | None = None
        ) -> None:
            raise OSError("link down")

    session = Session(BrokenClient(), scan_cfg=FAST)
    await session.end_session()  # must not raise


# --- Session: notification plumbing -------------------------------------------------------------


def test_handle_notification_counts_frames() -> None:
    client = FakeClient()
    session = Session(client, scan_cfg=FAST)
    frame = a6_frame([a6_record()])
    assert session.handle_notification(frame[:5]) == 0
    assert session.handle_notification(frame[5:]) == 1
    assert session.frames == (frame,)
    assert session.handle_notification(b"\x00\x01") == 0  # stray bytes
    assert session.frames == (frame,)


async def test_full_command_sequence_order() -> None:
    """The documented session flow: clock -> measurements -> user ids -> disconnect."""
    client = FakeClient()
    session = Session(client, scan_cfg=FAST)
    await session.subscribe()

    clock_task = asyncio.create_task(session.set_clock(DEFAULT_WHEN))
    await client.wait_for_writes(1)
    client.deliver(ack_frame())
    await clock_task

    meas_task = asyncio.create_task(session.get_measurements())
    await client.wait_for_writes(2)
    client.deliver(a6_frame([a6_record()]))
    await meas_task

    ids_task = asyncio.create_task(session.get_user_ids())
    await client.wait_for_writes(3)
    client.deliver(user_id_frame(1))
    await ids_task

    await session.end_session()
    expected = [
        cmd_set_clock(DEFAULT_WHEN),
        cmd_get_measurements(),
        cmd_get_user_id(),
        cmd_disconnect(),
    ]
    assert client.writes == expected


def test_discovered_device_defaults() -> None:
    dev = DiscoveredDevice(address="AA:BB")
    assert dev.name is None and dev.rssi is None
    assert TEST_DEVICE.address == "AA:BB:CC:DD:EE:FF"
