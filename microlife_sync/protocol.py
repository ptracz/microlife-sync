"""Wire protocol of Microlife Bluetooth blood pressure monitors (BP B6 Connect family).

The protocol was reverse engineered from Microlife's Android app debug logs,
verified against two open-source implementations (attribution below) and
confirmed against Microlife's official Android SDK (v3.0.7): its decompiled
protocol layer supplied the command codes, the record layouts and the flag-bit
meanings documented here (no SDK code is used). It is implemented as pure
functions and small stateful helpers with no I/O, so everything in this module
is unit-testable without Bluetooth hardware.

Frame format (identical in both directions)::

    4D <marker> <len_hi> <len_lo> <payload ... last payload byte is the checksum>

* ``marker`` is ``0xFF`` for host -> monitor requests; monitor responses start with
  ``0x3A`` (the two bytes read as ``b"M:"`` in the reference implementations).
* ``len`` is the big-endian length of everything after the length field (payload
  including the checksum), so a complete frame is ``4 + len`` bytes long.
* ``checksum`` is the final byte: ``(sum of all preceding bytes) & 0xFF``.

Commands are ``build_command(code, args)`` frames: the first payload byte is the
command code, the rest are arguments (the full code table sits with the
``COMMAND_*`` constants below). Known responses:

* "set" commands are answered with a 6-byte ACK frame whose payload is ``0x81``;
  a rejected command with the 6-byte NACK frame ``4D 3A 00 02 F1 1A`` (payload
  ``0xF1``).
* "get measurements" is answered with one or more frames carrying the stored
  readings (see the two record layouts below).
* "get user id" is answered with a frame whose payload holds the currently
  selected user slot (byte 1), the two stored 20-byte names (payload bytes
  2..21 and 23..42, each followed by an age byte at 22 and 43) plus
  firmware/version data that is not decoded here; the raw frame is preserved.

Two measurement record layouts are known in the device family. Which one a given
monitor uses is detected at runtime (or forced through configuration):

``bp3gy`` (BP3GY1-2N, BPHJE2-D, B6 Connect - "4G" in Microlife's SDK)
    The 38-byte payload preamble, per the SDK's "4G" history answer: byte 0
    echoes the command (0x00), byte 1 the mode, byte 2 the number of "current"
    measurements (0 in a history answer), byte 3 the history measurement number
    - the count of records that follow - byte 4 the selected user slot (1 or
    2), byte 5 the MAM state, bytes 6..37 reserved (zero on the captured
    device). Records of 10 bytes follow, oldest first: ``sys, dia, pulse,
    year(=2000+value), month, day, hour, minute``, a flag byte and one
    trailing zero byte. The flag byte, matched against the symbols the monitor
    shows next to readings in memory recall and confirmed by the SDK: bit 7 a
    cuff-fit field ("cuffokr"), bit 6 an IHB (irregular heartbeat) indication,
    bit 5 an AFIBsens atrial-fibrillation indication, bits 4-3 a MAM
    (Microlife Average Mode) level 0-3 (every MAM-icon reading arrived at
    level 3), bit 2 "G-sensor status present" and bits 1-0 the G-sensor status
    (bits 0-2 always 0 on the captured device). The byte is preserved verbatim.

``a6`` (BP A6 BT)
    Byte 7 of the frame holds the number of stored measurements; 7-byte records
    follow from frame byte 33, oldest first:
    ``sys, dia, pulse, b3, b4, minute, b6`` where the date is bit-packed:
    ``day = b3 & 0x1F``, ``hour = b4 & 0x1F``, ``month = ((b4 >> 6) << 2) | (b3 >> 6)``,
    ``minute = minute & 0x3F``, ``year = 2000 + (b6 & 0x7F)``; bit 7 of ``b6`` is an
    unknown flag (candidate AFib/invalid marker on newer models) and is preserved.

Every raw response frame and every raw record is preserved by callers, so even
fields that are not decoded yet are never lost (full-fidelity requirement).

Attribution (both MIT licensed; frame format, commands and record layouts were
derived from these projects):

* joergmlpts/blood-pressure-monitor - https://github.com/joergmlpts/blood-pressure-monitor
* roabiss/HA-Microlife-BP-A6-BT - https://github.com/roabiss/HA-Microlife-BP-A6-BT
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Final

LOGGER = logging.getLogger(__name__)

# --- GATT identifiers (identical across the verified Microlife models) ---------

SERVICE_UUID: Final = "0000fff0-0000-1000-8000-00805f9b34fb"
NOTIFY_CHARACTERISTIC_UUID: Final = "0000fff1-0000-1000-8000-00805f9b34fb"
WRITE_CHARACTERISTIC_UUID: Final = "0000fff2-0000-1000-8000-00805f9b34fb"

# --- Framing constants ----------------------------------------------------------

FRAME_START: Final = 0x4D  # 'M'
REQUEST_MARKER: Final = 0xFF
RESPONSE_MARKER: Final = 0x3A  # ':' - monitor responses start with b"M:"
HEADER_LENGTH: Final = 4
MAX_WRITE_LEN: Final = 20  # commands are written to FFF2 in chunks of at most 20 bytes
ACK: Final = 0x81  # payload of the frame answering a successful "set" command

# Command codes (first payload byte of a request frame). The full set, per
# Microlife's SDK: 0x00 read all history, 0x03 clear history, 0x04 disconnect,
# 0x05 read user/version data, 0x06 write user id, 0x07 read the last
# measurement, 0x0B read device info (Err 1/2/3/5 counters), 0x0C read device
# time, 0x0D write device time, 0x0E check transmit ok, 0x0F read serial number.
COMMAND_GET_MEASUREMENTS: Final = 0x00
COMMAND_DISCONNECT: Final = 0x04
COMMAND_GET_USER_ID: Final = 0x05
COMMAND_SET_CLOCK: Final = 0x0D

# "Get measurements" trailer, per the SDK: six reserved zero bytes plus the
# user selector 0xFD ("Current User"; 1 or 2 select a specific user). The same
# trailer was published by both reference projects.
_GET_MEASUREMENTS_ARGS: Final = bytes([0, 0, 0, 0, 0, 0, 0xFD])

# --- Record layout constants ----------------------------------------------------

# bp3gy layout: 38-byte preamble (command echo at index 0, mode at 1,
# "current" measurement count at 2, history measurement number at 3, user slot
# at 4, MAM state at 5, reserved zeros at 6..37), then records of stride 10
# from payload index 38: 8 data bytes, 1 flag byte, 1 trailing zero.
BP3GY_PREAMBLE_LEN: Final = 38
BP3GY_COUNT_OFFSET: Final = 3  # preamble index: history measurement number
BP3GY_SLOT_OFFSET: Final = 4  # preamble index: selected user slot (1 or 2)
BP3GY_RECORD_STRIDE: Final = 10
BP3GY_RECORD_DATA_LEN: Final = 8
BP3GY_RECORD_FLAG_OFFSET: Final = 8  # index within the record stride

# bp3gy record flag bits - confirmed against Microlife's SDK and the symbols
# shown in the monitor's memory recall. Bit 7 is the cuff-fit field
# ("cuffokr"; the SDK docs describe a wristband tightness value 0/1 - on the
# captured arm-cuff device it is 1 on every transferred record, and the one
# reading the recall showed without a cuff icon is absent from every download).
# Bits 1-0 with bit 2 form the G-sensor status (always "absent" on the captured
# device). Everything stays inside the preserved flag byte.
BP3GY_FLAG_CUFFOKR: Final = 0x80
BP3GY_FLAG_IHB: Final = 0x40  # irregular heartbeat
BP3GY_FLAG_AFIB: Final = 0x20  # AFIBsens indication
BP3GY_FLAG_MAM: Final = 0x18  # MAM level field, bits 4-3 (0-3); nonzero = MAM
BP3GY_FLAG_GSENSOR_PRESENT: Final = 0x04
BP3GY_FLAG_GSENSOR_STATUS: Final = 0x03

# a6 layout: count at frame index 7, records from frame index 33, 7 bytes each.
A6_COUNT_OFFSET: Final = 7
A6_RECORDS_OFFSET: Final = 33
A6_RECORD_LEN: Final = 7

# user-id response (payload indices, after stripping header and checksum)
USER_ID_PAYLOAD_OFFSET: Final = 4
USER_SLOT_OFFSET: Final = 1
MAX_ID_LENGTH: Final = 20
USER1_NAME_OFFSET: Final = 2
USER1_AGE_OFFSET: Final = 22  # age byte directly after the first name
USER2_NAME_OFFSET: Final = 23
USER2_AGE_OFFSET: Final = 43  # age byte directly after the second name
MAX_USER_AGE: Final = 150  # stored ages outside 1..MAX_USER_AGE count as "unset"


class ProtocolError(Exception):
    """The monitor sent something that is not a valid frame or response."""


class RecordLayout(StrEnum):
    """Record layout used by a monitor's "get measurements" answer."""

    BP3GY = "bp3gy"
    A6 = "a6"


def checksum(data: bytes) -> int:
    """Checksum of ``data``: the sum of all bytes modulo 256."""
    return sum(data) & 0xFF


def build_command(command: int, args: bytes = b"") -> bytes:
    """Build a host -> monitor request frame for ``command`` with ``args``."""
    length = 1 + len(args) + 1  # command byte + args + checksum
    frame = bytes([FRAME_START, REQUEST_MARKER, (length >> 8) & 0xFF, length & 0xFF, command])
    frame += args
    return frame + bytes([checksum(frame)])


def cmd_get_measurements() -> bytes:
    """Request frame downloading all stored measurements."""
    return build_command(COMMAND_GET_MEASUREMENTS, _GET_MEASUREMENTS_ARGS)


def cmd_disconnect() -> bytes:
    """Frame telling the monitor the session is over."""
    return build_command(COMMAND_DISCONNECT)


def cmd_set_clock(now: datetime) -> bytes:
    """Frame setting the monitor clock to local time ``now`` (year encoded as year-2000)."""
    return build_command(
        COMMAND_SET_CLOCK,
        bytes([now.year - 2000, now.month, now.day, now.hour, now.minute, now.second]),
    )


def cmd_get_user_id() -> bytes:
    """Frame requesting the stored user id(s) and the selected user slot."""
    return build_command(COMMAND_GET_USER_ID)


def split_writes(frame: bytes, chunk_size: int = MAX_WRITE_LEN) -> Iterable[bytes]:
    """Split a frame into GATT write chunks of at most ``chunk_size`` bytes."""
    for start in range(0, len(frame), chunk_size):
        yield frame[start : start + chunk_size]


def is_ack(frame: bytes) -> bool:
    """True if ``frame`` is the monitor's confirmation of a "set" command."""
    return len(frame) == HEADER_LENGTH + 2 and frame[HEADER_LENGTH] == ACK


def verify_frame(frame: bytes) -> bytes:
    """Validate a complete frame (start byte + checksum); return it or raise."""
    if len(frame) < HEADER_LENGTH + 1 or frame[0] != FRAME_START:
        raise ProtocolError(f"not a frame: {frame!r}")
    expected = checksum(frame[:-1])
    if expected != frame[-1]:
        raise ProtocolError(f"checksum mismatch: computed {expected:02X}, received {frame[-1]:02X}")
    return frame


class FrameParser:
    """Reassemble raw notification chunks into complete, checksum-verified frames.

    Handles partial frames spanning several notifications, several frames merged
    into one notification (observed on Raspberry Pi; see joergmlpts issue #5) and
    leading stray bytes. Invalid frames are dropped with a warning; parsing
    continues with the remaining buffer.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()

    def reset(self) -> None:
        """Drop everything received so far."""
        self._buffer.clear()

    def feed(self, chunk: bytes) -> list[bytes]:
        """Add a notification chunk; return all frames that became complete."""
        self._buffer.extend(chunk)
        frames: list[bytes] = []
        while True:
            if not self._buffer:
                break
            if self._buffer[0] != FRAME_START:
                # Stray data: drop bytes until the next frame start.
                index = self._buffer.find(FRAME_START, 1)
                if index == -1:
                    self._buffer.clear()
                    break
                del self._buffer[:index]
                continue
            if len(self._buffer) < HEADER_LENGTH:
                break
            length = (self._buffer[2] << 8) | self._buffer[3]
            if length == 0:
                # Degenerate frame; resynchronise by dropping the first byte.
                del self._buffer[0]
                continue
            total = HEADER_LENGTH + length
            if len(self._buffer) < total:
                break  # wait for more data
            frame = bytes(self._buffer[:total])
            del self._buffer[:total]
            try:
                frames.append(verify_frame(frame))
            except ProtocolError as error:
                LOGGER.warning("dropping invalid frame: %s", error)
        return frames


# --- Measurement data model -----------------------------------------------------


@dataclass(frozen=True, slots=True)
class Measurement:
    """One blood pressure reading stored in the monitor.

    ``raw`` always holds the exact record bytes as received, so no stored value
    is lost even when a field is not (yet) decoded.
    """

    systolic: int
    diastolic: int
    pulse: int
    measured_at: datetime | None  # monitor local wall time, no time zone
    raw: bytes
    layout: RecordLayout
    flag: int | None = None  # raw flag byte as received (a6: b6 & 0x80)
    mam: bool | None = None  # MAM reading (bp3gy flag bits 4-3: level != 0)
    afib: bool | None = None  # AFIBsens atrial-fibrillation indication (bp3gy bit 5)
    ihb: bool | None = None  # irregular heartbeat indication (bp3gy flag bit 6)
    user_slot: int | None = None  # filled in by the caller when known


@dataclass(frozen=True, slots=True)
class MeasurementsReport:
    """Decoded answer (or merged answers) to the "get measurements" command."""

    layout: RecordLayout
    reported_count: int | None  # device-reported record count, None if layout has none
    measurements: list[Measurement]
    invalid_records: int  # records that failed plausibility/date validation
    raw_frames: list[bytes]  # complete response frames, preserved verbatim

    @property
    def complete(self) -> bool:
        """True when every record reported by the device was decoded or counted."""
        if self.reported_count is None:
            return True
        return len(self.measurements) + self.invalid_records >= self.reported_count


@dataclass(frozen=True, slots=True)
class UserIds:
    """User slots stored in the monitor (BP B6 Connect holds two users)."""

    selected_slot: int | None
    names: dict[int, str]
    ages: dict[int, int] = field(default_factory=dict)  # slot -> age; unset slots absent
    frame: bytes | None = None  # the raw response frame, kept for the audit log


def _printable_name(data: bytes) -> str:
    """Keep printable ASCII bytes of a stored name, like the reference client.

    Trailing zeros and spaces are padding, not part of the name: a live B6
    Connect pads the 20-byte fields with '0' characters and leaves unset
    names fully zeroed.
    """
    text = "".join(chr(b) for b in data if 0x20 <= b < 0x80)
    return text.strip().rstrip("0 ")


# (slot, name offset, age offset) per stored user
_USER_SLOTS: Final = (
    (1, USER1_NAME_OFFSET, USER1_AGE_OFFSET),
    (2, USER2_NAME_OFFSET, USER2_AGE_OFFSET),
)


def parse_user_ids(frame: bytes) -> UserIds:
    """Decode a "get user id" response frame (checksum must already be verified).

    Fields are parsed defensively: a frame too short to hold an age byte simply
    omits it, and an age outside ``1..MAX_USER_AGE`` counts as "unset" (the
    device stores 0 when no age was entered). The raw frame rides along on the
    result so callers can audit-log it.
    """
    verify_frame(frame)
    payload = frame[USER_ID_PAYLOAD_OFFSET:-1]
    selected: int | None = None
    if len(payload) > USER_SLOT_OFFSET and payload[USER_SLOT_OFFSET] in (1, 2):
        selected = int(payload[USER_SLOT_OFFSET])
    names: dict[int, str] = {}
    ages: dict[int, int] = {}
    for slot, name_offset, age_offset in _USER_SLOTS:
        name = _printable_name(payload[name_offset : name_offset + MAX_ID_LENGTH])
        if name:
            names[slot] = name
        if age_offset < len(payload):
            age = payload[age_offset]
            if 0 < age <= MAX_USER_AGE:
                ages[slot] = age
    return UserIds(selected, names, ages, frame)


def _validate_values(systolic: int, diastolic: int, pulse: int) -> bool:
    """Plausibility check shared by both layouts (same rules as the A6 reference)."""
    return bool(systolic) and bool(diastolic) and bool(pulse) and diastolic < systolic


def _parse_a6_record(record: bytes) -> Measurement | None:
    systolic, diastolic, pulse, b3, b4, minute_byte, b6 = record
    day = b3 & 0x1F
    hour = b4 & 0x1F
    month = ((b4 >> 6) << 2) | (b3 >> 6)
    minute = minute_byte & 0x3F
    year = 2000 + (b6 & 0x7F)
    if not _validate_values(systolic, diastolic, pulse):
        return None
    try:
        measured_at = datetime(year, month, day, hour, minute)
    except ValueError:
        return None
    return Measurement(
        systolic=systolic,
        diastolic=diastolic,
        pulse=pulse,
        measured_at=measured_at,
        raw=bytes(record),
        layout=RecordLayout.A6,
        flag=b6 & 0x80,
    )


def parse_a6_frame(frame: bytes) -> MeasurementsReport:
    """Decode an ``a6``-layout measurements response (BP A6 BT layout)."""
    verify_frame(frame)
    if len(frame) < A6_RECORDS_OFFSET + 1:
        raise ProtocolError(f"short a6 answer of {len(frame)} bytes")
    reported = frame[A6_COUNT_OFFSET]
    available = (len(frame) - A6_RECORDS_OFFSET - 1) // A6_RECORD_LEN
    measurements: list[Measurement] = []
    invalid = 0
    for index in range(available):
        start = A6_RECORDS_OFFSET + index * A6_RECORD_LEN
        measurement = _parse_a6_record(frame[start : start + A6_RECORD_LEN])
        if measurement is None:
            invalid += 1
        else:
            measurements.append(measurement)
    return MeasurementsReport(
        layout=RecordLayout.A6,
        reported_count=reported,
        measurements=measurements,
        invalid_records=invalid,
        raw_frames=[frame],
    )


def _parse_bp3gy_record(record: bytes, user_slot: int | None = None) -> Measurement | None:
    (systolic, diastolic, pulse, year, month, day, hour, minute) = record[:BP3GY_RECORD_DATA_LEN]
    flag = record[BP3GY_RECORD_FLAG_OFFSET]  # bit layout above; kept verbatim
    if not _validate_values(systolic, diastolic, pulse):
        return None
    try:
        measured_at = datetime(2000 + year, month, day, hour, minute)
    except ValueError:
        return None
    return Measurement(
        systolic=systolic,
        diastolic=diastolic,
        pulse=pulse,
        measured_at=measured_at,
        raw=bytes(record[: BP3GY_RECORD_FLAG_OFFSET + 1]),  # data + flag, no pad byte
        layout=RecordLayout.BP3GY,
        flag=flag,
        mam=bool(flag & BP3GY_FLAG_MAM),
        afib=bool(flag & BP3GY_FLAG_AFIB),
        ihb=bool(flag & BP3GY_FLAG_IHB),
        user_slot=user_slot,
    )


def parse_bp3gy_frame(frame: bytes) -> MeasurementsReport:
    """Decode a ``bp3gy``-layout measurements response (BP3GY1-2N / BPHJE2-D layout)."""
    verify_frame(frame)
    payload = frame[HEADER_LENGTH:-1]
    if len(payload) < BP3GY_PREAMBLE_LEN:
        raise ProtocolError(f"short bp3gy answer of {len(frame)} bytes")
    reported = payload[BP3GY_COUNT_OFFSET]  # history measurement number
    slot = payload[BP3GY_SLOT_OFFSET]
    user_slot = int(slot) if slot in (1, 2) else None  # same guard as parse_user_ids
    records_blob = payload[BP3GY_PREAMBLE_LEN:]
    available = len(records_blob) // BP3GY_RECORD_STRIDE
    measurements: list[Measurement] = []
    invalid = 0
    for index in range(available):
        start = index * BP3GY_RECORD_STRIDE
        record = records_blob[start : start + BP3GY_RECORD_STRIDE]
        measurement = _parse_bp3gy_record(record, user_slot)
        if measurement is None:
            invalid += 1
        else:
            measurements.append(measurement)
    return MeasurementsReport(
        layout=RecordLayout.BP3GY,
        reported_count=reported,
        measurements=measurements,
        invalid_records=invalid,
        raw_frames=[frame],
    )


def _a6_shape_matches(frame: bytes) -> bool:
    """True if the frame fits the a6 layout by size.

    A paged download may declare a total record count that exceeds what a
    single page carries, so the count field only breaks ties when the frame
    size fits both layouts (e.g. 83 bytes = 7 a6 records or 4 bp3gy records);
    otherwise the size alone decides.
    """
    if len(frame) < A6_RECORDS_OFFSET + 1:
        return False
    if (len(frame) - A6_RECORDS_OFFSET - 1) % A6_RECORD_LEN != 0:
        return False
    if _bp3gy_shape_matches(frame):
        available = (len(frame) - A6_RECORDS_OFFSET - 1) // A6_RECORD_LEN
        return frame[A6_COUNT_OFFSET] == available
    return True


def _bp3gy_shape_matches(frame: bytes) -> bool:
    """True if the frame fits the bp3gy layout (preamble + whole 10-byte records)."""
    payload_len = len(frame) - HEADER_LENGTH - 1
    if payload_len < BP3GY_PREAMBLE_LEN + BP3GY_RECORD_STRIDE:
        return False
    return (payload_len - BP3GY_PREAMBLE_LEN) % BP3GY_RECORD_STRIDE == 0


def detect_layout(frame: bytes) -> RecordLayout:
    """Detect which record layout a measurements response uses."""
    if _a6_shape_matches(frame):
        return RecordLayout.A6
    if _bp3gy_shape_matches(frame):
        return RecordLayout.BP3GY
    raise ProtocolError(f"unrecognised measurements response of {len(frame)} bytes")


def parse_measurements(frame: bytes, layout: RecordLayout | None = None) -> MeasurementsReport:
    """Decode one measurements response frame.

    ``layout`` forces a layout; when omitted it is detected from the frame shape.
    If auto-detection yields only invalid records, the other layout is tried as a
    fallback (a mis-detected frame then still parses).
    """
    verify_frame(frame)
    if layout is not None:
        return _parse_with_layout(frame, layout)
    detected = detect_layout(frame)
    report = _parse_with_layout(frame, detected)
    if report.measurements and report.invalid_records == 0:
        return report
    other = RecordLayout.BP3GY if detected is RecordLayout.A6 else RecordLayout.A6
    try:
        fallback = _parse_with_layout(frame, other)
    except ProtocolError:
        return report  # the other layout cannot even hold this frame
    if len(fallback.measurements) > len(report.measurements):
        LOGGER.debug("layout %s fell back to %s", detected.value, other.value)
        return fallback
    return report


def _parse_with_layout(frame: bytes, layout: RecordLayout) -> MeasurementsReport:
    if layout is RecordLayout.A6:
        return parse_a6_frame(frame)
    return parse_bp3gy_frame(frame)


def merge_reports(reports: Sequence[MeasurementsReport]) -> MeasurementsReport:
    """Merge several response frames (paged downloads) into one report."""
    if not reports:
        raise ProtocolError("no reports to merge")
    first = reports[0]
    measurements = [m for report in reports for m in report.measurements]
    raw_frames = [f for report in reports for f in report.raw_frames]
    reported = next((r.reported_count for r in reports if r.reported_count is not None), None)
    invalid = sum(r.invalid_records for r in reports)
    return MeasurementsReport(
        layout=first.layout,
        reported_count=reported,
        measurements=measurements,
        invalid_records=invalid,
        raw_frames=raw_frames,
    )
