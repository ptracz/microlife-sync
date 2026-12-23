"""Command line interface (stdlib ``argparse`` only).

Subcommands::

    microlife-sync scan                     list monitors matching the filter
    microlife-sync gatt-dump [--address A]  dump the GATT tree (Phase 0 tool)
    microlife-sync sync [--once]            one scan+sync cycle
    microlife-sync daemon                   watch loop (systemd / Docker CMD)
    microlife-sync list [--last N]          show recent measurements from the store
    microlife-sync stats [--days N]         per-user averages over a recent window
    microlife-sync version                  print the version

Exit codes: 0 success, 1 no monitor found / command failed, 2 config error.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .config import AppConfig, ConfigError, load_config
from .device import BleakDevice, DiscoveredDevice
from .export import Exporter
from .monitor import SyncService
from .mqtt import MqttPublisher
from .store import Store

LOGGER = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="microlife-sync",
        description="Monitor and sync a Microlife BP B6 Connect blood pressure "
        "monitor over Bluetooth LE.",
    )
    parser.add_argument(
        "--config", type=Path, default=None, metavar="PATH", help="config file (TOML)"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging on stderr")
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="discover matching monitors")
    p_scan.add_argument("--timeout", type=float, default=None, help="scan seconds")

    p_dump = sub.add_parser("gatt-dump", help="dump the monitor's GATT tree")
    p_dump.add_argument("--address", default=None, metavar="MAC", help="skip scanning")

    p_sync = sub.add_parser("sync", help="one scan+sync cycle")
    p_sync.add_argument("--once", action="store_true", help="accepted for clarity; the default")

    sub.add_parser("daemon", help="watch for the monitor and sync continuously")

    p_list = sub.add_parser("list", help="show stored measurements")
    p_list.add_argument("--last", type=int, default=20, metavar="N", help="rows to show")

    p_stats = sub.add_parser("stats", help="per-user averages over a recent window")
    p_stats.add_argument("--days", type=int, default=28, metavar="N", help="window in days")
    p_stats.add_argument("--user", type=int, default=None, metavar="N", help="only this slot")

    sub.add_parser("version", help="print the version and exit")
    return parser


def _install_stop_handlers(stop: asyncio.Event) -> None:
    """Stop the daemon gracefully on SIGINT/SIGTERM (best effort per platform)."""
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        # Windows / non-main thread: add_signal_handler is unavailable there and
        # KeyboardInterrupt still terminates the process.
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError, AttributeError):
            loop.add_signal_handler(sig, stop.set)


def _build_service(config: AppConfig, device: BleakDevice) -> SyncService:
    store = Store(config.storage.db_path)
    exporter = Exporter(config.storage.resolved_csv(), config.storage.resolved_json())
    publisher = MqttPublisher(config.mqtt)
    return SyncService(config, store, exporter, publisher, device)


async def _cmd_scan(args: argparse.Namespace, config: AppConfig) -> int:
    device = BleakDevice(config.device, config.scan)
    timeout = args.timeout if args.timeout is not None else config.scan.scan_timeout
    found = await device.scan(timeout)
    if not found:
        print("No matching monitor found. Is it advertising? (take a measurement,")
        print("or press the Bluetooth/Time button; close the phone app first)")
        return 1
    for dev in found:
        print(f"{dev.address}  {dev.name or '(no name)'}  rssi {dev.rssi}")
    return 0


async def _cmd_gatt_dump(args: argparse.Namespace, config: AppConfig) -> int:
    device = BleakDevice(config.device, config.scan)
    if args.address:
        target = DiscoveredDevice(address=args.address)
    else:
        found = await device.scan(config.scan.scan_timeout)
        if not found:
            print("No matching monitor found for scanning; pass --address MAC")
            return 1
        target = found[0]
    print(await device.gatt_dump(target))
    return 0


async def _cmd_sync(args: argparse.Namespace, config: AppConfig) -> int:
    del args  # "sync" is always a single cycle; --once is accepted for clarity
    device = BleakDevice(config.device, config.scan)
    service = _build_service(config, device)
    try:
        summary = await service.sync_once()
    finally:
        service.close()
    print(summary.describe())
    return 0 if summary.device is not None else 1


async def _cmd_daemon(args: argparse.Namespace, config: AppConfig) -> int:
    del args
    device = BleakDevice(config.device, config.scan)
    service = _build_service(config, device)
    stop = asyncio.Event()
    _install_stop_handlers(stop)
    LOGGER.info(
        "daemon starting (db=%s, mqtt=%s)",
        config.storage.db_path,
        "on" if config.mqtt else "off",
    )
    try:
        await service.run(stop)
    finally:
        service.close()
    return 0


def _symbols(row: sqlite3.Row) -> str:
    """MAM/AFIB/IHB markers from the decoded symbol columns."""
    marks = [
        name for name, column in (("MAM", "mam"), ("AFIB", "afib"), ("IHB", "ihb")) if row[column]
    ]
    return "+".join(marks) or "-"


def _cmd_list(args: argparse.Namespace, config: AppConfig) -> int:
    with Store(config.storage.db_path) as store:
        rows = store.recent(max(1, args.last))
        if not rows:
            print("No measurements stored yet.")
            return 0
        print(
            f"{'measured_at':<17} {'sys':>4} {'dia':>4} {'pulse':>5} "
            f"{'user':>4} {'flag':>4}  {'symbols':<12} device"
        )
        for row in rows:
            print(
                f"{row['measured_at'] or '?':<17} {row['systolic']:>4} {row['diastolic']:>4} "
                f"{row['pulse']:>5} {row['user_slot'] or '-':>4} "
                f"{('-' if row['flag'] is None else hex(row['flag'])):>4}  "
                f"{_symbols(row):<12} {row['device_name'] or row['device_mac']}"
            )
    return 0


def _cmd_stats(args: argparse.Namespace, config: AppConfig) -> int:
    days = max(1, args.days)
    with Store(config.storage.db_path) as store:
        rows = store.averages(days, user_slot=args.user)
        if not rows:
            print(f"No measurements in the last {days} day(s).")
            return 0
        names = {row["user_slot"]: row["name"] for row in store.users() if row["name"]}
        print(
            f"{'user':>4}  {'name':<21} {'n':>3}  {'avg sys':>7}  {'avg dia':>7}"
            f"  {'avg pulse':>9}  first .. last"
        )
        for row in rows:
            slot = row["user_slot"]
            slot_text = str(slot) if slot is not None else "-"
            name = names.get(slot, "") if slot is not None else ""
            first = (row["first_at"] or "?")[:16]
            last = (row["last_at"] or "?")[:16]
            print(
                f"{slot_text:>4}  {name:<21} {row['n']:>3}"
                f"  {row['avg_systolic']:>7.1f}  {row['avg_diastolic']:>7.1f}"
                f"  {row['avg_pulse']:>9.1f}  {first} .. {last}"
            )
    return 0


def _setup_logging(config: AppConfig, verbose: bool) -> None:
    level = "DEBUG" if verbose else getattr(logging, config.log_level, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stderr,
    )


async def _dispatch(args: argparse.Namespace, config: AppConfig) -> int:
    if args.command == "list":
        return _cmd_list(args, config)
    if args.command == "stats":
        return _cmd_stats(args, config)
    handlers = {
        "scan": _cmd_scan,
        "gatt-dump": _cmd_gatt_dump,
        "sync": _cmd_sync,
        "daemon": _cmd_daemon,
    }
    return await handlers[args.command](args, config)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "version":
        print(f"microlife-sync {__version__}")
        return 0
    try:
        config = load_config(args.config)
    except ConfigError as error:
        print(f"config error: {error}", file=sys.stderr)
        return 2
    _setup_logging(config, args.verbose)
    if sys.platform == "win32":
        # aiomqtt/paho-mqtt rely on loop.add_reader/add_writer, which the Windows
        # default Proactor event loop does not implement; the selector loop does.
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        return asyncio.run(_dispatch(args, config))
    except KeyboardInterrupt:
        return 130
