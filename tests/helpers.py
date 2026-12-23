"""Shared test fixtures: synthetic protocol frames and fake collaborators.

All frames here follow the documented wire format (see ``protocol.py``) and use
made-up values - no real patient data anywhere in the test suite.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import datetime

from microlife_sync.device import DiscoveredDevice, SyncResult
from microlife_sync.protocol import (
    FRAME_START,
    RESPONSE_MARKER,
    Measurement,
    MeasurementsReport,
    RecordLayout,
    checksum,
)

DEFAULT_WHEN = datetime(2026, 3, 15, 9, 30)


# --- frame builders ----------------------------------------------------------------


def response_frame(payload: bytes) -> bytes:
    """Complete monitor -> host frame: header + payload + checksum."""
    length = len(payload) + 1  # everything after the length field, checksum included
    frame = bytes([FRAME_START, RESPONSE_MARKER, (length >> 8) & 0xFF, length & 0xFF])
    frame += payload
    return frame + bytes([checksum(frame)])


def ack_frame() -> bytes:
    """The 6-byte frame confirming a successful "set" command."""
    return response_frame(bytes([0x81]))


def a6_record(
    systolic: int = 120,
    diastolic: int = 80,
    pulse: int = 70,
    when: datetime = DEFAULT_WHEN,
    flag_bit: bool = False,
) -> bytes:
    """One 7-byte ``a6`` record; inverts the documented bit packing."""
    b3 = (when.day & 0x1F) | ((when.month & 0x03) << 6)
    b4 = (when.hour & 0x1F) | ((when.month >> 2) << 6)
    minute = when.minute & 0x3F
    b6 = ((when.year - 2000) & 0x7F) | (0x80 if flag_bit else 0x00)
    return bytes([systolic, diastolic, pulse, b3, b4, minute, b6])


def a6_frame(records: Sequence[bytes], count: int | None = None) -> bytes:
    """A measurements response in the ``a6`` layout (count at frame index 7)."""
    reported = len(records) if count is None else count
    preamble = bytearray(29)  # frame indices 4..32; the count lives at frame index 7
    preamble[3] = reported
    return response_frame(bytes(preamble) + b"".join(records))


def bp3gy_record(
    systolic: int = 120,
    diastolic: int = 80,
    pulse: int = 70,
    when: datetime = DEFAULT_WHEN,
    trailing: bytes = b"\x00\x00",
) -> bytes:
    """One 10-byte ``bp3gy`` record: 8 data bytes, a flag byte, a trailing zero.

    ``trailing`` fills the last two record bytes (flag + pad); the default keeps
    both zero.
    """
    data = [
        systolic,
        diastolic,
        pulse,
        when.year - 2000,
        when.month,
        when.day,
        when.hour,
        when.minute,
    ]
    return bytes(data) + trailing


def bp3gy_frame(records: Sequence[bytes], *, count: int | None = None, slot: int = 2) -> bytes:
    """A measurements response in the ``bp3gy`` layout (38-byte preamble, 10-byte stride).

    The preamble mirrors the live capture and Microlife's SDK: command echo 0x00
    at frame index 4, mode and "current" measurement count zero (indices 5-6),
    the history measurement number (record count) at index 7 and the selected
    user slot at index 8.
    """
    reported = len(records) if count is None else count
    preamble = bytearray(38)
    preamble[3] = reported
    preamble[4] = slot
    return response_frame(bytes(preamble) + b"".join(records))


def user_id_frame(
    slot: int = 1,
    name1: bytes = b"Anna",
    name2: bytes = b"Bob",
    age1: int = 0,
    age2: int = 0,
) -> bytes:
    """A "get user id" response: slot byte, two 20-byte names, an age byte after each."""

    def pad(name: bytes) -> bytes:
        return name.ljust(20, b"\x00")[:20]

    payload = bytes([0x05, slot]) + pad(name1) + bytes([age1]) + pad(name2) + bytes([age2])
    return response_frame(payload)


# --- data-model builders ------------------------------------------------------------


def make_measurement(
    systolic: int = 120,
    diastolic: int = 80,
    pulse: int = 70,
    when: datetime | None = DEFAULT_WHEN,
    *,
    raw: bytes | None = None,
    layout: RecordLayout = RecordLayout.A6,
    flag: int | None = None,
    mam: bool | None = None,
    afib: bool | None = None,
    ihb: bool | None = None,
    user_slot: int | None = None,
) -> Measurement:
    default_raw = a6_record(systolic, diastolic, pulse, when) if when else b"\x00" * 7
    return Measurement(
        systolic=systolic,
        diastolic=diastolic,
        pulse=pulse,
        measured_at=when,
        raw=raw if raw is not None else default_raw,
        layout=layout,
        flag=flag,
        mam=mam,
        afib=afib,
        ihb=ihb,
        user_slot=user_slot,
    )


def make_report(
    measurements: Sequence[Measurement],
    *,
    reported: int | None = None,
    invalid: int = 0,
    layout: RecordLayout = RecordLayout.A6,
    raw_frames: Sequence[bytes] | None = None,
) -> MeasurementsReport:
    default_frames = [bytes([FRAME_START, RESPONSE_MARKER, i]) for i in range(len(measurements))]
    return MeasurementsReport(
        layout=layout,
        reported_count=reported if reported is not None else len(measurements),
        measurements=list(measurements),
        invalid_records=invalid,
        raw_frames=list(raw_frames) if raw_frames is not None else default_frames,
    )


def empty_report() -> MeasurementsReport:
    return make_report([], reported=0, raw_frames=[])


# --- fake collaborators ---------------------------------------------------------------


TEST_DEVICE = DiscoveredDevice(address="AA:BB:CC:DD:EE:FF", name="BP B6 Connect", rssi=-60)


class FakeBleDevice:
    """``BleDevice`` stand-in driven by scripted outcomes (no radio involved)."""

    def __init__(
        self,
        devices: Sequence[DiscoveredDevice] = (),
        outcomes: Sequence[SyncResult | BaseException] = (),
    ) -> None:
        self.devices = list(devices)
        self.outcomes: list[SyncResult | BaseException] = list(outcomes)
        self.sync_calls: list[DiscoveredDevice] = []
        self.scan_count = 0
        self.closed = False
        self.stop_event: asyncio.Event | None = None
        self.stop_after = 1 << 30

    async def scan(self, _timeout: float) -> list[DiscoveredDevice]:
        self.scan_count += 1
        if self.stop_event is not None and self.scan_count >= self.stop_after:
            self.stop_event.set()
        return list(self.devices)

    async def sync(self, device: DiscoveredDevice) -> SyncResult:
        self.sync_calls.append(device)
        outcome = (
            self.outcomes.pop(0) if self.outcomes else SyncResult(device, empty_report(), None)
        )
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def gatt_dump(self, device: DiscoveredDevice) -> str:
        return f"service 0000fff0-0000-1000-8000-00805f9b34fb  # fake for {device.address}"

    async def close(self) -> None:
        self.closed = True


class FakePublisher:
    """Records publisher calls instead of talking to a broker."""

    def __init__(self) -> None:
        self.measurements: list[
            tuple[str, list[Measurement], str | None, int | None, str | None]
        ] = []
        self.availability: list[tuple[str | None, bool]] = []
        self.enabled = True

    async def publish_measurements(
        self,
        device_mac: str,
        measurements: Sequence[Measurement],
        *,
        device_name: str | None = None,
        user_slot: int | None = None,
        user_name: str | None = None,
    ) -> int:
        self.measurements.append(
            (device_mac, list(measurements), device_name, user_slot, user_name)
        )
        return len(measurements)

    async def publish_availability(self, device_mac: str | None, online: bool) -> None:
        self.availability.append((device_mac, online))


class FakeClient:
    """``_SessionClient`` stand-in: records writes, lets tests deliver notifications."""

    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.subscribed = False
        self.callback: Callable[..., None] | None = None

    async def start_notify(self, _char_specifier: str, callback: Callable[..., None]) -> None:
        self.subscribed = True
        self.callback = callback

    async def write_gatt_char(
        self, _char_specifier: str, data: bytes, response: bool | None = None
    ) -> None:
        self.writes.append(bytes(data))

    def deliver(self, *chunks: bytes) -> None:
        """Push notification chunks through the subscribed callback."""
        assert self.callback is not None, "start_notify was not called"
        for chunk in chunks:
            self.callback(None, bytearray(chunk))

    async def wait_for_writes(self, expected: int) -> None:
        """Yield until at least ``expected`` writes have happened in total.

        Waiting for a *count* (not "any write") matters in multi-command tests:
        a stale write from a previous command would otherwise return immediately
        and the notification could be delivered before the new command's
        response mark is fixed.
        """
        while len(self.writes) < expected:
            await asyncio.sleep(0)
