"""CLI tests: every subcommand against a fake BLE device and a tmp config."""

import asyncio
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import ClassVar

import pytest
from helpers import TEST_DEVICE, FakeBleDevice, make_measurement, make_report

import microlife_sync.cli as cli
from microlife_sync import __version__
from microlife_sync.config import load_config
from microlife_sync.device import DiscoveredDevice, SyncResult
from microlife_sync.protocol import RecordLayout, UserIds
from microlife_sync.store import Store


def fake_device_class(
    devices: Sequence[DiscoveredDevice] = (),
    outcomes: Sequence[SyncResult | BaseException] = (),
    scan_raises: BaseException | None = None,
) -> type:
    """Build a ``cli.BleakDevice`` replacement with the CLI's constructor signature."""

    class Fake(FakeBleDevice):
        instances: ClassVar[list["Fake"]] = []

        def __init__(self, device_cfg, scan_cfg) -> None:
            super().__init__(devices, outcomes)
            Fake.instances.append(self)

        async def scan(self, timeout: float) -> list[DiscoveredDevice]:
            if scan_raises is not None:
                raise scan_raises
            return await super().scan(timeout)

    return Fake


@pytest.fixture
def config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A config whose storage lives in tmp_path; cwd isolated from the repo."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MICROLIFE_SYNC_CONFIG", raising=False)
    path = tmp_path / "config.toml"
    path.write_text(
        "[storage]\n"
        f'db_path = "{(tmp_path / "m.db").as_posix()}"\n'
        f'csv_path = "{(tmp_path / "m.csv").as_posix()}"\n'
        f'json_path = "{(tmp_path / "m.json").as_posix()}"\n',
        encoding="utf-8",
    )
    return path


# --- version and config errors ----------------------------------------------------------------


def test_version_short_circuits(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["version"]) == 0
    assert capsys.readouterr().out.strip() == f"microlife-sync {__version__}"


def test_missing_subcommand_exits() -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main([])
    assert exit_info.value.code == 2


def test_missing_config_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)  # stay out of any real ./config.toml fallback
    missing = tmp_path / "nope.toml"
    assert cli.main(["--config", str(missing), "scan"]) == 2
    assert "config error" in capsys.readouterr().err


def test_broken_toml_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.toml").write_text("[device\nbroken = ", encoding="utf-8")
    assert cli.main(["scan"]) == 2
    assert "config error" in capsys.readouterr().err


# --- scan -----------------------------------------------------------------------------------


def test_scan_lists_matches(
    config_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = fake_device_class(devices=[TEST_DEVICE])
    monkeypatch.setattr(cli, "BleakDevice", fake)
    assert cli.main(["scan"]) == 0
    out = capsys.readouterr().out
    assert "AA:BB:CC:DD:EE:FF" in out
    assert "BP B6 Connect" in out
    assert "rssi -60" in out


def test_scan_no_monitor_exit_1(
    config_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = fake_device_class()
    monkeypatch.setattr(cli, "BleakDevice", fake)
    assert cli.main(["scan", "--timeout", "0.5"]) == 1
    assert "No matching monitor found" in capsys.readouterr().out


# --- gatt-dump ------------------------------------------------------------------------------


def test_gatt_dump_with_address(
    config_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = fake_device_class()
    monkeypatch.setattr(cli, "BleakDevice", fake)
    assert cli.main(["gatt-dump", "--address", "AA:BB:CC:DD:EE:FF"]) == 0
    assert "service 0000fff0" in capsys.readouterr().out
    assert fake.instances[0].sync_calls == []  # no session was opened


def test_gatt_dump_without_address_uses_scan(
    config_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = fake_device_class(devices=[TEST_DEVICE])
    monkeypatch.setattr(cli, "BleakDevice", fake)
    assert cli.main(["gatt-dump"]) == 0
    assert "fake for AA:BB:CC:DD:EE:FF" in capsys.readouterr().out


def test_gatt_dump_scan_failure_exit_1(
    config_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "BleakDevice", fake_device_class())
    assert cli.main(["gatt-dump"]) == 1
    assert "pass --address" in capsys.readouterr().out


# --- sync -----------------------------------------------------------------------------------


def test_sync_stores_and_reports(
    config_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    m = make_measurement(when=datetime(2026, 3, 15, 9, 30))
    result = SyncResult(TEST_DEVICE, make_report([m]), None)
    monkeypatch.setattr(cli, "BleakDevice", fake_device_class([TEST_DEVICE], [result]))
    assert cli.main(["sync"]) == 0
    out = capsys.readouterr().out
    assert "1 new" in out
    assert "1 total" in out
    assert (tmp_path / "m.csv").exists()
    assert (tmp_path / "m.json").exists()
    with Store(tmp_path / "m.db") as store:
        assert store.count() == 1


def test_sync_no_monitor_exit_1(
    config_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "BleakDevice", fake_device_class())
    assert cli.main(["sync"]) == 1
    assert "no monitor advertising" in capsys.readouterr().out


# --- list -------------------------------------------------------------------------------------


def test_list_empty(config_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["list"]) == 0
    assert "No measurements stored yet" in capsys.readouterr().out


def test_list_shows_rows(
    config_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with Store(tmp_path / "m.db") as store:
        store.insert_measurements(
            "AA:BB",
            "BP B6",
            [
                make_measurement(135, 88, 72, flag=0x80),
                make_measurement(
                    140,
                    92,
                    79,
                    datetime(2026, 3, 16, 9, 30),
                    layout=RecordLayout.BP3GY,
                    flag=0xF8,
                    mam=True,
                    afib=True,
                    ihb=True,
                ),
            ],
        )
    assert cli.main(["list", "--last", "5"]) == 0
    out = capsys.readouterr().out
    assert "measured_at" in out
    assert "2026-03-15 09:30:00" in out
    assert "135" in out and "88" in out
    assert "0x80" in out
    assert "symbols" in out
    assert "MAM+AFIB+IHB" in out
    assert "BP B6" in out


# --- stats -------------------------------------------------------------------------------------


def test_stats_empty_store(config_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["stats"]) == 0
    assert "No measurements in the last 28 day(s)." in capsys.readouterr().out


def test_stats_shows_averages_with_names(
    config_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.now()
    with Store(tmp_path / "m.db") as store:
        store.save_users(UserIds(1, {1: "Anna"}, {1: 67}))
        store.insert_measurements(
            "AA:BB",
            "BP B6",
            [
                make_measurement(120, 80, 70, now - timedelta(days=1), user_slot=1, raw=b"\x01"),
                make_measurement(140, 90, 80, now - timedelta(days=2), user_slot=1, raw=b"\x02"),
            ],
        )
    assert cli.main(["stats"]) == 0
    out = capsys.readouterr().out
    assert "Anna" in out
    assert "130.0" in out
    assert "85.0" in out
    assert "75.0" in out


def test_stats_days_and_user_filters(
    config_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.now()
    with Store(tmp_path / "m.db") as store:
        store.insert_measurements(
            "AA:BB",
            "BP",
            [
                make_measurement(120, 80, 70, now - timedelta(days=100), user_slot=1, raw=b"\x01"),
                make_measurement(110, 70, 60, now - timedelta(days=100), user_slot=2, raw=b"\x02"),
            ],
        )
    assert cli.main(["stats", "--days", "28"]) == 0
    assert "No measurements in the last 28 day(s)." in capsys.readouterr().out
    assert cli.main(["stats", "--days", "120", "--user", "2"]) == 0
    out = capsys.readouterr().out
    assert "110.0" in out
    assert "120.0" not in out  # --user excludes the other slot


def test_stats_parser_defaults() -> None:
    args = cli.build_parser().parse_args(["stats"])
    assert args.command == "stats"
    assert args.days == 28
    assert args.user is None


# --- daemon -------------------------------------------------------------------------------------


def test_daemon_keyboard_interrupt_exits_130(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = fake_device_class(scan_raises=KeyboardInterrupt())
    monkeypatch.setattr(cli, "BleakDevice", fake)
    assert cli.main(["daemon"]) == 130
    assert fake.instances[0].closed is True  # run()'s finally closed the radio


# --- parser and logging helpers ---------------------------------------------------------------


def test_parser_defaults() -> None:
    args = cli.build_parser().parse_args(["--verbose", "list", "--last", "3"])
    assert args.verbose is True
    assert args.command == "list"
    assert args.last == 3
    assert args.config is None


def test_scan_timeout_default_is_none() -> None:
    args = cli.build_parser().parse_args(["scan"])
    assert args.timeout is None
    assert args.command == "scan"


def test_install_stop_handlers_is_best_effort() -> None:
    # On platforms without add_signal_handler this must not raise.
    async def exercise() -> None:
        stop = asyncio.Event()
        cli._install_stop_handlers(stop)
        stop.set()
        assert stop.is_set()

    asyncio.run(exercise())


def test_setup_logging_is_repeatable(config_path: Path) -> None:
    config = load_config(config_path)
    cli._setup_logging(config, verbose=True)
    cli._setup_logging(config, verbose=False)
