"""Monitor service: watch for the advertisement, sync, store, export, publish.

The daemon loop is a thin orchestrator - every side effect lives in a small
collaborator behind an interface (``BleDevice`` for the radio, ``Store`` for
SQLite, ``Exporter`` for CSV/JSON, ``MqttPublisher`` for the optional broker),
all injected here, so the whole flow is testable without hardware.

A single ``sync_once`` cycle:

1. scan for monitors matching the config filter (near-continuous when run from
   ``daemon``: the monitor only advertises ~2 minutes after a measurement, so
   scanning must be repeated without long gaps);
2. open a session with the first healthy candidate (busy devices - the phone
   app holding the connection - are skipped);
3. audit-log every raw response frame, then store the parsed records (dedupe by
   raw bytes keeps re-syncs idempotent);
4. rewrite the CSV/JSON exports and publish **only the new** measurements via
   MQTT (when configured).

Missed windows self-heal: readings stay in the monitor's memory (99 per user)
and are picked up at the next measurement or a manual Bluetooth/Time press.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass

from .config import AppConfig
from .device import BleDevice, DeviceBusyError, DeviceError, DiscoveredDevice, SyncResult
from .export import Exporter
from .mqtt import MqttPublisher
from .protocol import MeasurementsReport
from .store import Store

LOGGER = logging.getLogger(__name__)


def _published_user_name(name: str | None) -> str | None:
    """Keep human-looking profile names; hide ID-like tokens.

    A live B6 Connect stores device tokens like "342916798CQ" in the name
    fields when no human name was ever entered. Publishing those puts
    gibberish in front of the user, so the published name stays None and
    consumers (e.g. the HA User sensor) fall back to the slot number.
    """
    if name is None or any(char.isdigit() for char in name):
        return None
    return name


@dataclass(frozen=True, slots=True)
class SyncSummary:
    """What one sync cycle achieved (for CLI output and logging)."""

    device: DiscoveredDevice | None = None
    scanned: int = 0
    stored: int = 0
    total: int = 0
    published: int = 0
    complete: bool = True

    def describe(self) -> str:
        if self.device is None:
            if self.scanned:
                return f"no monitor synced ({self.scanned} candidate(s) failed)"
            return "no monitor advertising"
        who = f"{self.device.name or 'monitor'} [{self.device.address}]"
        if not self.stored:
            return f"{who}: no new measurements ({self.total} stored)"
        parts = [f"{self.stored} new", f"{self.total} total"]
        if self.published:
            parts.append(f"{self.published} published")
        if not self.complete:
            parts.append("INCOMPLETE download")
        return f"{who}: " + ", ".join(parts)


class SyncService:
    """Watches for the monitor and runs store/export/publish on every cycle."""

    def __init__(
        self,
        config: AppConfig,
        store: Store,
        exporter: Exporter,
        publisher: MqttPublisher,
        device: BleDevice,
    ) -> None:
        self._config = config
        self._store = store
        self._exporter = exporter
        self._publisher = publisher
        self._device = device

    async def sync_once(self) -> SyncSummary:
        """One watch+sync cycle; returns what was stored (never raises for radio errors)."""
        devices = await self._device.scan(self._config.scan.scan_timeout)
        if not devices:
            LOGGER.debug("scan found no matching monitor")
            return SyncSummary(scanned=0)
        LOGGER.info("scan found %d candidate(s)", len(devices))
        for device in devices:
            LOGGER.info(
                "candidate %s (%s, rssi %s)", device.name or "?", device.address, device.rssi
            )
            try:
                result = await self._device.sync(device)
            except DeviceBusyError as error:
                LOGGER.warning("monitor busy - phone app connected? (%s)", error)
                continue
            except (DeviceError, OSError, TimeoutError) as error:
                LOGGER.warning("sync with %s failed: %s", device.address, error)
                continue
            return await self._process(result)
        return SyncSummary(scanned=len(devices))

    async def _process(self, result: SyncResult) -> SyncSummary:
        """Store one sync result, then export and publish the new measurements."""
        device = result.device
        report: MeasurementsReport = result.report
        self._store.insert_raw_frames(device.address, report.raw_frames)
        user_ids = result.user_ids
        if user_ids is not None:
            # Audit-log the raw user-id frame and refresh the stored profiles -
            # even when this sync found no new measurements.
            if user_ids.frame is not None:
                self._store.insert_raw_frames(device.address, [user_ids.frame])
            self._store.save_users(user_ids)
        if not report.measurements:
            LOGGER.info("%s reports no stored measurements", device.address)
            return SyncSummary(
                device=device, scanned=1, total=self._store.count(), complete=report.complete
            )
        user_slot = user_ids.selected_slot if user_ids else None
        stored_name = self._store.user_name(user_slot) if user_slot is not None else None
        user_name = _published_user_name(stored_name)
        new = self._store.insert_measurements(
            device.address, device.name, report.measurements, user_slot=user_slot
        )
        csv_rows, json_rows = self._exporter.dump(self._store.rows())
        published = await self._publisher.publish_measurements(
            device.address,
            new,
            device_name=device.name,
            user_slot=user_slot,
            user_name=user_name,
        )
        LOGGER.info(
            "synced %s: %d new of %d decoded, %d total (csv %d, json %d, mqtt %d)%s",
            device.address,
            len(new),
            len(report.measurements),
            self._store.count(),
            csv_rows,
            json_rows,
            published,
            "" if report.complete else " [INCOMPLETE]",
        )
        return SyncSummary(
            device=device,
            scanned=1,
            stored=len(new),
            total=self._store.count(),
            published=published,
            complete=report.complete,
        )

    async def run(self, stop: asyncio.Event) -> None:
        """Daemon loop: sync cycles separated by ``sync_cooldown``; exits on ``stop``."""
        availability_mac = self._config.device.mac
        await self._publisher.publish_availability(availability_mac, True)
        try:
            while not stop.is_set():
                try:
                    summary = await self.sync_once()
                    LOGGER.info("cycle done: %s", summary.describe())
                except Exception:
                    # A daemon must survive any single-cycle failure (CancelledError
                    # is a BaseException and is *not* caught here - shutdown works).
                    LOGGER.exception("sync cycle crashed; continuing")
                cooldown = self._config.scan.sync_cooldown
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), cooldown)
        finally:
            await self._publisher.publish_availability(availability_mac, False)
            await self._device.close()

    def close(self) -> None:
        """Release local resources (SQLite handle)."""
        self._store.close()
