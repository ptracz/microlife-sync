"""Monitor service tests: the sync cycle and daemon loop against fake collaborators."""

import asyncio
import sqlite3
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import pytest
from helpers import (
    TEST_DEVICE,
    FakeBleDevice,
    FakePublisher,
    empty_report,
    make_measurement,
    make_report,
    user_id_frame,
)

from microlife_sync.config import AppConfig, DeviceConfig, ScanConfig, StorageConfig
from microlife_sync.device import (
    DeviceBusyError,
    DeviceTimeoutError,
    DiscoveredDevice,
    SyncResult,
    UserIds,
)
from microlife_sync.export import Exporter
from microlife_sync.monitor import SyncService, SyncSummary
from microlife_sync.protocol import Measurement
from microlife_sync.store import Store

OTHER_DEVICE = DiscoveredDevice(address="11:22:33:44:55:66", name="BP B6", rssi=-70)


def result_with_report(
    report,
    slot: int | None = None,
    device: DiscoveredDevice = TEST_DEVICE,
    names: dict[int, str] | None = None,
) -> SyncResult:
    user_ids = UserIds(slot, names or {}) if slot is not None else None
    return SyncResult(device, report, user_ids)


def sync_result(measurements: Sequence[Measurement], slot: int | None = None) -> SyncResult:
    report = make_report(list(measurements)) if measurements else empty_report()
    return result_with_report(report, slot)


@pytest.fixture
def build(tmp_path: Path):
    """Factory: real store/exporter + fake radio and broker, all in tmp_path."""

    def _build(
        devices: Sequence[DiscoveredDevice] = (),
        outcomes: Sequence[SyncResult | BaseException] = (),
        device: FakeBleDevice | None = None,
    ) -> tuple[SyncService, FakeBleDevice, FakePublisher, Store]:
        config = AppConfig(
            device=DeviceConfig(),
            scan=ScanConfig(scan_timeout=0.1, sync_cooldown=0.0),
            storage=StorageConfig(db_path=tmp_path / "m.db"),
        )
        radio = device if device is not None else FakeBleDevice(devices, outcomes)
        publisher = FakePublisher()
        store = Store(config.storage.db_path)
        exporter = Exporter(config.storage.resolved_csv(), config.storage.resolved_json())
        svc = SyncService(config, store, exporter, publisher, radio)
        return svc, radio, publisher, store

    return _build


# --- sync_once ---------------------------------------------------------------------------


async def test_sync_once_without_devices(build) -> None:
    svc, device, publisher, store = build()
    summary = await svc.sync_once()
    assert summary == SyncSummary(device=None, scanned=0)
    assert summary.describe() == "no monitor advertising"
    assert device.scan_count == 1
    assert device.sync_calls == []
    assert publisher.measurements == []
    assert store.count() == 0


async def test_sync_once_stores_exports_publishes(build, tmp_path: Path) -> None:
    m1 = make_measurement(120, 80, 70, datetime(2026, 3, 15, 9, 30))
    m2 = make_measurement(121, 81, 71, datetime(2026, 3, 16, 9, 30))
    svc, device, publisher, store = build([TEST_DEVICE], [sync_result([m1, m2], slot=2)])
    summary = await svc.sync_once()
    assert summary.device == TEST_DEVICE
    assert summary.stored == 2
    assert summary.total == 2
    assert summary.published == 2
    assert summary.complete is True
    assert "2 new" in summary.describe()

    assert store.count() == 2
    assert all(row["user_slot"] == 2 for row in store.rows())
    frames = store._conn.execute("SELECT COUNT(*) FROM raw_frames").fetchone()[0]
    assert frames == 2  # one dummy raw frame per measurement in the report

    csv_lines = (tmp_path / "measurements.csv").read_text(encoding="utf-8").splitlines()
    assert len(csv_lines) == 3  # header + two rows
    assert publisher.measurements == [(TEST_DEVICE.address, [m1, m2], TEST_DEVICE.name, 2, None)]
    assert device.sync_calls == [TEST_DEVICE]


async def test_sync_once_is_idempotent(build) -> None:
    m = make_measurement()
    svc, _device, publisher, store = build([TEST_DEVICE], [sync_result([m]), sync_result([m])])
    first = await svc.sync_once()
    second = await svc.sync_once()
    assert first.stored == 1
    assert second.stored == 0
    assert second.total == 1
    assert second.published == 0
    assert store.count() == 1
    assert publisher.measurements[1] == (TEST_DEVICE.address, [], TEST_DEVICE.name, None, None)
    assert "no new measurements" in second.describe()


async def test_sync_once_stores_selected_user_slot(build, tmp_path: Path) -> None:
    m = make_measurement()
    svc, _device, _publisher, store = build([TEST_DEVICE], [sync_result([m], slot=1)])
    await svc.sync_once()
    assert store.rows()[0]["user_slot"] == 1


async def test_sync_once_publishes_resolved_user_name(build) -> None:
    m1 = make_measurement(120, 80, 70, datetime(2026, 3, 15, 9, 30))
    m2 = make_measurement(121, 81, 71, datetime(2026, 3, 16, 9, 30))
    svc, _device, publisher, store = build(
        [TEST_DEVICE],
        [
            result_with_report(make_report([m1]), slot=1, names={1: "Anna"}),
            sync_result([m2], slot=1),
        ],
    )
    await svc.sync_once()
    await svc.sync_once()
    # The name rides along with the profile in the first sync and is read back
    # from the store afterwards - both publishes carry it in the JSON.
    assert publisher.measurements[0] == (
        TEST_DEVICE.address,
        [m1],
        TEST_DEVICE.name,
        1,
        "Anna",
    )
    assert publisher.measurements[1] == (
        TEST_DEVICE.address,
        [m2],
        TEST_DEVICE.name,
        1,
        "Anna",
    )
    assert store.users()[0]["name"] == "Anna"


async def test_sync_once_hides_id_like_user_names(build) -> None:
    # A live monitor stores device tokens in the name fields; publishing them
    # would put gibberish into HA, so the publish carries no name and the
    # HA User sensor falls back to the slot number.
    m = make_measurement()
    svc, _device, publisher, _store = build(
        [TEST_DEVICE],
        [result_with_report(make_report([m]), slot=1, names={1: "342916798CQ"})],
    )
    await svc.sync_once()
    assert publisher.measurements[0][3] == 1
    assert publisher.measurements[0][4] is None


async def test_sync_once_user_ids_without_slot_stores_null(build, tmp_path: Path) -> None:
    m = make_measurement()
    # User ids were read, but no slot is selected -> the row keeps a NULL slot.
    result = SyncResult(TEST_DEVICE, make_report([m]), UserIds(None, {}))
    svc, _device, _publisher, store = build([TEST_DEVICE], [result])
    await svc.sync_once()
    assert store.rows()[0]["user_slot"] is None


async def test_sync_once_empty_report_stores_nothing(build) -> None:
    svc, _device, publisher, store = build([TEST_DEVICE], [sync_result([])])
    summary = await svc.sync_once()
    assert summary.stored == 0
    assert summary.total == 0
    assert summary.device == TEST_DEVICE
    assert summary.describe().endswith("no new measurements (0 stored)")
    assert publisher.measurements == []  # nothing new to publish
    assert store.count() == 0


async def test_sync_once_stores_user_profiles(build) -> None:
    m = make_measurement()
    user_ids = UserIds(1, {1: "Anna", 2: "Bob"}, {1: 67, 2: 45})
    result = SyncResult(TEST_DEVICE, make_report([m]), user_ids)
    svc, _device, _publisher, store = build([TEST_DEVICE], [result])
    await svc.sync_once()
    rows = store.users()
    assert [(r["user_slot"], r["name"], r["age"]) for r in rows] == [
        (1, "Anna", 67),
        (2, "Bob", 45),
    ]


async def test_sync_once_refreshes_profiles_without_new_measurements(build) -> None:
    # A sync that stored nothing must still keep the user profiles current.
    result = SyncResult(TEST_DEVICE, empty_report(), UserIds(1, {1: "Anna"}, {1: 67}))
    svc, _device, _publisher, store = build([TEST_DEVICE], [result])
    summary = await svc.sync_once()
    assert summary.stored == 0
    assert store.count() == 0
    assert [(r["user_slot"], r["name"], r["age"]) for r in store.users()] == [(1, "Anna", 67)]


async def test_sync_once_audit_logs_the_user_id_frame(build) -> None:
    m = make_measurement()
    user_ids = UserIds(1, {1: "Anna", 2: "Bob"}, {}, user_id_frame())
    result = SyncResult(TEST_DEVICE, make_report([m]), user_ids)
    svc, _device, _publisher, store = build([TEST_DEVICE], [result])
    await svc.sync_once()
    frames = store._conn.execute("SELECT COUNT(*) FROM raw_frames").fetchone()[0]
    assert frames == 2  # the report's dummy frame + the raw user-id response


async def test_sync_once_busy_device_is_skipped(build) -> None:
    m = make_measurement()
    # The scripted result must carry the device it "synced" - the summary and
    # publisher calls are driven by result.device, not by scan order.
    result = result_with_report(make_report([m]), device=OTHER_DEVICE)
    svc, device, publisher, store = build(
        [TEST_DEVICE, OTHER_DEVICE],
        [DeviceBusyError("org.bluez.Error.Busy"), result],
    )
    summary = await svc.sync_once()
    assert summary.device == OTHER_DEVICE
    assert summary.stored == 1
    assert [call.address for call in device.sync_calls] == [
        TEST_DEVICE.address,
        OTHER_DEVICE.address,
    ]
    assert publisher.measurements[0][0] == OTHER_DEVICE.address
    assert store.count() == 1


async def test_sync_once_failure_continues_and_reports(build) -> None:
    svc, _device, _publisher, _store = build([TEST_DEVICE], [DeviceTimeoutError("no response")])
    summary = await svc.sync_once()
    assert summary.device is None
    assert summary.scanned == 1
    assert summary.describe() == "no monitor synced (1 candidate(s) failed)"


async def test_sync_once_incomplete_report_flagged(build) -> None:
    report = make_report([make_measurement()], reported=5)  # device claims 5 records
    svc, _device, _publisher, _store = build([TEST_DEVICE], [result_with_report(report)])
    summary = await svc.sync_once()
    assert summary.complete is False
    assert summary.describe().endswith("INCOMPLETE download")


# --- daemon loop -------------------------------------------------------------------------


async def test_run_with_preset_stop_does_nothing(build) -> None:
    svc, device, publisher, _store = build()
    stop = asyncio.Event()
    stop.set()
    await svc.run(stop)
    assert device.scan_count == 0
    assert publisher.availability == [(None, True), (None, False)]
    assert device.closed is True


async def test_run_loops_until_stop_sets_itself(build) -> None:
    svc, device, publisher, _store = build()
    stop = asyncio.Event()
    device.stop_event = stop
    device.stop_after = 2
    await asyncio.wait_for(svc.run(stop), timeout=5)
    assert device.scan_count == 2
    assert publisher.availability == [(None, True), (None, False)]
    assert device.closed is True


async def test_run_survives_crashing_cycle(build, caplog: pytest.LogCaptureFixture) -> None:
    class CrashingThenIdle(FakeBleDevice):
        async def scan(self, _timeout: float) -> list[DiscoveredDevice]:
            self.scan_count += 1
            if self.scan_count == 1:
                raise RuntimeError("scan exploded")
            if self.stop_event is not None and self.scan_count >= self.stop_after:
                self.stop_event.set()
            return []

    crashing = CrashingThenIdle()
    crashing.stop_after = 2
    svc, _radio, _publisher, _store = build(device=crashing)
    stop = asyncio.Event()
    crashing.stop_event = stop
    caplog.set_level("ERROR", logger="microlife_sync.monitor")
    await asyncio.wait_for(svc.run(stop), timeout=5)
    assert crashing.scan_count == 2
    assert "sync cycle crashed" in caplog.text


async def test_service_close_releases_store(build) -> None:
    svc, _device, _publisher, _store = build([TEST_DEVICE], [sync_result([make_measurement()])])
    svc.close()
    # The closed store must surface an error rather than silently "work".
    with pytest.raises(sqlite3.ProgrammingError):
        await svc.sync_once()


# --- summary formatting ----------------------------------------------------------------------


def test_describe_variants() -> None:
    assert SyncSummary().describe() == "no monitor advertising"
    assert SyncSummary(scanned=3).describe() == "no monitor synced (3 candidate(s) failed)"
    who = "BP B6 Connect [AA:BB:CC:DD:EE:FF]"
    assert (
        SyncSummary(device=TEST_DEVICE, scanned=1, total=7).describe()
        == f"{who}: no new measurements (7 stored)"
    )
    assert (
        SyncSummary(device=TEST_DEVICE, scanned=1, stored=2, total=9, published=2).describe()
        == f"{who}: 2 new, 9 total, 2 published"
    )
    assert (
        SyncSummary(device=TEST_DEVICE, scanned=1, stored=1, total=2, complete=False)
        .describe()
        .endswith("INCOMPLETE download")
    )
    assert (
        SyncSummary(device=DiscoveredDevice(address="AA"), scanned=1, stored=1, total=1)
        .describe()
        .startswith("monitor [AA]")
    )
