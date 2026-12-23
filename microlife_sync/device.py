"""Bluetooth LE transport: discovery, sync sessions and GATT dumps (bleak + tenacity).

Layering: ``protocol.py`` owns the wire format (pure functions); this module owns
everything that touches a radio. ``BleDevice`` is the interface the monitor loop
depends on, ``BleakDevice`` is the real implementation, and ``Session`` runs one
command/response exchange over an already connected client. ``Session`` talks to
a minimal client protocol instead of ``bleak.BleakClient`` directly, so the whole
exchange (framing, merged notifications, timeouts) is unit-testable without
hardware.

Session flow (ported from the MIT-licensed reference clients, see ``protocol.py``
for attribution): connect -> subscribe to the FFF1 notify characteristic -> set
clock -> download measurements (reassembled across notifications, possibly
paged) -> read user ids -> send the session-end frame -> disconnect.

Robustness notes:

* Notifications may arrive **merged** (reply + ACK, or several replies in one
  chunk - observed on Raspberry Pi, joergmlpts issue #5) or **split** across
  several chunks. ``protocol.FrameParser`` reassembles; responses are matched by
  position and shape, never by asserting exact chunk lengths.
* The monitor only advertises for ~2 minutes after a measurement (official
  manual), so the daemon must call ``scan`` repeatedly and ``sync`` must finish
  well inside that window.
* When the phone app holds the single BLE connection, connect attempts fail as
  "busy"; ``is_busy_error`` classifies that so the daemon can back off instead
  of retrying immediately.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol, runtime_checkable

from bleak import BleakClient, BleakScanner
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.exc import BleakError
from bleak.uuids import normalize_uuid_str
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from .config import DeviceConfig, ScanConfig
from .protocol import (
    MAX_ID_LENGTH,
    MAX_WRITE_LEN,
    NOTIFY_CHARACTERISTIC_UUID,
    SERVICE_UUID,
    USER2_NAME_OFFSET,
    USER_ID_PAYLOAD_OFFSET,
    WRITE_CHARACTERISTIC_UUID,
    FrameParser,
    MeasurementsReport,
    ProtocolError,
    RecordLayout,
    UserIds,
    cmd_disconnect,
    cmd_get_measurements,
    cmd_get_user_id,
    cmd_set_clock,
    is_ack,
    merge_reports,
    parse_measurements,
    parse_user_ids,
    split_writes,
)

LOGGER = logging.getLogger(__name__)

# Small pauses between GATT write chunks / after the session-end frame; field
# reports show the monitor tolerates bursts better with them.
CHUNK_DELAY: Final = 0.05
COMMAND_DELAY: Final = 0.2

# Substrings that mark a connection failure as "another central (the phone app)
# holds the monitor". Heuristic - refined against live behaviour in Phase 0.
_BUSY_MARKERS: Final = ("busy", "refused", "in use", "already connected")


class DeviceError(Exception):
    """A BLE session with the monitor failed."""


class DeviceBusyError(DeviceError):
    """The monitor is connected to another central (e.g. the phone app)."""


class UnsupportedServiceError(DeviceError):
    """The connected device does not expose the Microlife FFF0 service."""


class DeviceTimeoutError(DeviceError):
    """The monitor did not answer a command within the configured timeout."""


@dataclass(frozen=True, slots=True)
class DiscoveredDevice:
    """A BLE device matching the configured monitor filter."""

    address: str
    name: str | None = None
    rssi: int | None = None


@dataclass(frozen=True, slots=True)
class SyncResult:
    """Outcome of one successful monitor session."""

    device: DiscoveredDevice
    report: MeasurementsReport
    user_ids: UserIds | None


def is_busy_error(error: BaseException) -> bool:
    """True if a connection failure looks like "device already connected"."""
    text = str(error).lower()
    return any(marker in text for marker in _BUSY_MARKERS)


def _error_text(error: BaseException) -> str:
    """Exception description that never degrades to an empty string.

    Bare ``TimeoutError()`` instances stringify to ``""``, which used to produce
    log lines like ``connect to <mac> failed: `` with no visible cause (observed
    on a weak-signal sync, 2026-12-23). Always name the type.
    """
    text = str(error)
    return f"{type(error).__name__}: {text}" if text else type(error).__name__


def matches_device(
    address: str,
    name: str | None,
    service_uuids: Sequence[str],
    cfg: DeviceConfig,
) -> bool:
    """Pure device-filter test used by :meth:`BleakDevice.scan`.

    A pinned MAC wins over everything else. Otherwise the device matches when it
    advertises the FFF0 service or its name starts with the configured prefix
    (an empty prefix disables name matching).
    """
    if cfg.mac:
        return address.lower() == cfg.mac.lower()
    wanted = SERVICE_UUID.lower()
    if any(normalize_uuid_str(uuid).lower() == wanted for uuid in service_uuids):
        return True
    if cfg.name_prefix and name:
        return name.lower().startswith(cfg.name_prefix.lower())
    return False


# --- single-command exchange over a connected client ----------------------------


class _SessionClient(Protocol):
    """The slice of ``bleak.BleakClient`` that :class:`Session` needs."""

    async def start_notify(
        self,
        char_specifier: str,
        callback: Callable[[BleakGATTCharacteristic, bytearray], None],
    ) -> None: ...

    async def write_gatt_char(
        self, char_specifier: str, data: bytes, response: bool | None = None
    ) -> None: ...


class Session:
    """One command/response exchange with a connected monitor.

    All notifications are fed into a single :class:`~.protocol.FrameParser`;
    complete frames are collected in order. Each command marks the current frame
    position before writing, then waits for the frames that answer it - merged or
    split notifications therefore cannot desynchronise the exchange.
    """

    def __init__(
        self,
        client: _SessionClient,
        *,
        layout: RecordLayout | None = None,
        scan_cfg: ScanConfig | None = None,
    ) -> None:
        self._client = client
        self._cfg = scan_cfg or ScanConfig()
        self._parser = FrameParser()
        self._frames: list[bytes] = []
        self._frame_event = asyncio.Event()
        self._layout = layout

    # -- notification plumbing ---------------------------------------------------

    def handle_notification(self, data: bytes) -> int:
        """Feed one raw notification chunk; returns the number of frames completed."""
        frames = self._parser.feed(data)
        self._frames.extend(frames)
        if frames:
            self._frame_event.set()
        return len(frames)

    def _on_notify(self, _characteristic: BleakGATTCharacteristic, data: bytearray) -> None:
        # Synchronous: bleak invokes callbacks on the event loop and ignores
        # (or awaits) the return value; buffering is cheap and never blocks.
        self.handle_notification(bytes(data))

    @property
    def frames(self) -> tuple[bytes, ...]:
        """Every complete frame received so far (audit trail)."""
        return tuple(self._frames)

    async def subscribe(self) -> None:
        """Start receiving monitor -> host notifications (FFF1)."""
        await self._client.start_notify(NOTIFY_CHARACTERISTIC_UUID, self._on_notify)

    # -- frame waiting -----------------------------------------------------------

    async def _await_response(
        self, mark: int, predicate: Callable[[bytes], bool], timeout: float, what: str
    ) -> bytes:
        """Wait for the first new frame after ``mark`` satisfying ``predicate``."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            for frame in self._frames[mark:]:
                if predicate(frame):
                    return frame
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise DeviceTimeoutError(f"no {what} within {timeout:g}s")
            try:
                await asyncio.wait_for(self._frame_event.wait(), remaining)
            except TimeoutError:
                raise DeviceTimeoutError(f"no {what} within {timeout:g}s") from None
            finally:
                self._frame_event.clear()

    async def _drain(self, mark: int, timeout: float, quiet: float) -> list[bytes]:
        """Collect new frames until ``quiet`` seconds pass without any (or ``timeout``)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        last = loop.time()
        while True:
            now = loop.time()
            if now - last >= quiet or now >= deadline:
                break
            try:
                await asyncio.wait_for(
                    self._frame_event.wait(), min(quiet - (now - last), deadline - now)
                )
                self._frame_event.clear()
                if len(self._frames) > mark:
                    last = loop.time()
            except TimeoutError:
                pass  # loop conditions decide when to stop
        return self._frames[mark:]

    # -- commands ------------------------------------------------------------------

    async def _send(self, request: bytes) -> int:
        """Write a request frame in <= ``MAX_WRITE_LEN`` GATT chunks; return the mark."""
        mark = len(self._frames)
        for chunk in split_writes(request, MAX_WRITE_LEN):
            try:
                await asyncio.wait_for(
                    self._client.write_gatt_char(WRITE_CHARACTERISTIC_UUID, bytes(chunk)),
                    self._cfg.command_timeout,
                )
            except TimeoutError:
                # A monitor that vanishes mid-write leaves the GATT write hanging
                # forever; fail the command instead of stalling the whole session.
                raise DeviceTimeoutError(
                    f"monitor did not accept a write within {self._cfg.command_timeout:g}s"
                ) from None
            await asyncio.sleep(CHUNK_DELAY)
        return mark

    async def set_clock(self, now: datetime | None = None) -> None:
        """Set the monitor clock and wait for its ACK."""
        stamp = now or datetime.now()
        mark = await self._send(cmd_set_clock(stamp))
        await self._await_response(mark, is_ack, self._cfg.command_timeout, "clock ack")
        LOGGER.debug("monitor clock set to %s", stamp.isoformat(sep=" "))

    async def get_measurements(self) -> MeasurementsReport:
        """Download all stored measurements, reassembling paged/merged responses."""
        mark = await self._send(cmd_get_measurements())
        frames = await self._drain(
            mark, self._cfg.download_timeout, self._cfg.download_quiet_timeout
        )
        reports = []
        for frame in frames:
            if is_ack(frame):
                continue
            try:
                reports.append(parse_measurements(frame, self._layout))
            except ProtocolError as error:
                LOGGER.debug("ignoring non-measurement frame (%d bytes): %s", len(frame), error)
        if not reports:
            raise DeviceTimeoutError(
                f"no measurements response within {self._cfg.download_timeout:g}s"
            )
        usable = [r for r in reports if r.measurements or r.invalid_records] or reports
        report = usable[0] if len(usable) == 1 else merge_reports(usable)
        if not report.complete:
            LOGGER.warning(
                "incomplete download: decoded %d of %s reported record(s)",
                len(report.measurements) + report.invalid_records,
                report.reported_count,
            )
        return report

    async def get_user_ids(self) -> UserIds | None:
        """Read the stored user ids and selected slot; None when unanswered."""
        mark = await self._send(cmd_get_user_id())
        try:
            frame = await self._await_response(
                mark,
                _is_user_id_response,
                self._cfg.command_timeout,
                "user-id response",
            )
        except DeviceTimeoutError as error:
            LOGGER.warning("%s; continuing without user ids", error)
            return None
        try:
            user_ids = parse_user_ids(frame)
        except ProtocolError as error:
            LOGGER.warning("unparsable user-id response: %s", error)
            return None
        LOGGER.info(
            "monitor user ids: selected slot %s, names %s, ages %s",
            user_ids.selected_slot,
            user_ids.names or "-",
            user_ids.ages or "-",
        )
        return user_ids

    async def end_session(self) -> None:
        """Tell the monitor the session is over (no response is expected)."""
        try:
            await self._send(cmd_disconnect())
            await asyncio.sleep(COMMAND_DELAY)
        except Exception as error:  # best effort: the link is torn down anyway
            LOGGER.debug("session-end frame failed: %s", _error_text(error))


def _is_user_id_response(frame: bytes) -> bool:
    """Shape test for the user-id answer: long payload, never an ACK.

    The layout holds the selected slot plus two 20-byte names, so the payload
    (frame bytes after the 4-byte header, without the checksum) is at least 43
    bytes. Sequential command/response ordering keeps this unambiguous.
    """
    if is_ack(frame):
        return False
    payload = frame[USER_ID_PAYLOAD_OFFSET:-1]
    return len(payload) >= USER2_NAME_OFFSET + MAX_ID_LENGTH


@runtime_checkable
class BleDevice(Protocol):
    """Interface the monitor loop depends on (implemented by ``BleakDevice`` and fakes)."""

    async def scan(self, timeout: float) -> list[DiscoveredDevice]: ...

    async def sync(self, device: DiscoveredDevice) -> SyncResult: ...

    async def gatt_dump(self, device: DiscoveredDevice) -> str: ...

    async def close(self) -> None: ...


# --- real BLE implementation ------------------------------------------------------


class BleakDevice:
    """``BleDevice`` on top of bleak: scan, retried sync sessions, GATT dumps."""

    def __init__(self, device_cfg: DeviceConfig, scan_cfg: ScanConfig) -> None:
        self._cfg = device_cfg
        self._scan_cfg = scan_cfg

    async def scan(self, timeout: float) -> list[DiscoveredDevice]:
        """Discover monitors matching the config filter, strongest signal first."""
        found = await BleakScanner.discover(timeout=timeout, return_adv=True)
        matches: dict[str, DiscoveredDevice] = {}
        for dev, adv in found.values():
            name = dev.name or adv.local_name
            if not matches_device(dev.address, name, adv.service_uuids, self._cfg):
                continue
            candidate = DiscoveredDevice(dev.address, name, adv.rssi)
            known = matches.get(dev.address.lower())
            if known is None or (candidate.rssi or -200) > (known.rssi or -200):
                matches[dev.address.lower()] = candidate
        return sorted(matches.values(), key=lambda d: -(d.rssi or -200))

    async def sync(self, device: DiscoveredDevice) -> SyncResult:
        """Run one full sync session, retrying transient failures with backoff."""
        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._scan_cfg.retry_attempts),
            wait=wait_exponential(multiplier=1.0, max=self._scan_cfg.backoff_max),
            retry=retry_if_exception(_retryable),
            before_sleep=_log_retry,
            reraise=True,
        )
        return await retrying(self._sync_once, device)

    async def gatt_dump(self, device: DiscoveredDevice) -> str:
        """Human-readable dump of the whole GATT tree (Phase 0 verification tool)."""
        client = BleakClient(device.address, timeout=self._scan_cfg.connect_timeout)
        try:
            await client.connect()
            services = client.services  # populated by the backend during connect()
            lines: list[str] = []
            for service in services:
                lines.append(f"service {service.uuid}")
                for char in service.characteristics:
                    properties = ", ".join(sorted(char.properties))
                    lines.append(f"  char {char.uuid} [{properties}]")
                    for desc in char.descriptors:
                        lines.append(f"    desc {desc.uuid}")
            return "\n".join(lines) if lines else "(empty GATT tree)"
        finally:
            await _safe_disconnect(client)

    async def close(self) -> None:
        """Nothing persistent to release (kept for interface symmetry)."""

    async def _sync_once(self, device: DiscoveredDevice) -> SyncResult:
        LOGGER.info("connecting to %s at %s", device.name or "?", device.address)
        client = BleakClient(
            device.address,
            timeout=self._scan_cfg.connect_timeout,
            pair=self._cfg.pair,
            services=[self._cfg.service_uuid],
        )
        try:
            await client.connect()
        except Exception as error:
            await _safe_disconnect(client)
            if is_busy_error(error):
                raise DeviceBusyError(f"{device.address}: {_error_text(error)}") from error
            raise DeviceError(
                f"connect to {device.address} failed: {_error_text(error)}"
            ) from error
        try:
            _verify_service(client, self._cfg.service_uuid)
            session = Session(
                client,
                layout=self._cfg.layout,
                scan_cfg=self._scan_cfg,
            )
            await session.subscribe()
            if self._cfg.set_clock:
                await session.set_clock()
            report = await session.get_measurements()
            user_ids = await session.get_user_ids() if self._cfg.read_user_ids else None
            await session.end_session()
        finally:
            await _safe_disconnect(client)
        return SyncResult(device=device, report=report, user_ids=user_ids)


async def _safe_disconnect(client: BleakClient) -> None:
    """Disconnect without raising (an already-down link must not mask errors)."""
    try:
        if client.is_connected:
            await client.disconnect()
    except Exception as error:  # pragma: no cover - defensive
        LOGGER.debug("disconnect failed: %s", _error_text(error))


def _verify_service(client: BleakClient, service_uuid: str) -> None:
    """Refuse to talk to a device without the Microlife FFF0 service."""
    services = client.services
    wanted = service_uuid.lower()
    if not any(str(service.uuid).lower() == wanted for service in services):
        raise UnsupportedServiceError(f"service {service_uuid} not present")


def _retryable(error: BaseException) -> bool:
    """Which failures are worth another attempt (busy/not-supported are not)."""
    if isinstance(error, (DeviceBusyError, UnsupportedServiceError)):
        return False
    return isinstance(error, (DeviceError, TimeoutError, OSError, BleakError))


def _log_retry(state: RetryCallState) -> None:
    outcome = state.outcome
    exception: BaseException | None = None
    if outcome is not None and outcome.failed:  # tenacity's Future: failed is a property
        exception = outcome.exception()
    reason = _error_text(exception) if exception is not None else "unknown error"
    LOGGER.warning(
        "sync attempt %d failed (%s); retrying in %.1fs",
        state.attempt_number,
        reason,
        state.upcoming_sleep,
    )
