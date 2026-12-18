# microlife-sync

Automatically download blood-pressure measurements from a **Microlife BP B6 Connect**
(and other Microlife BLE BP monitors of the same family) to a **Raspberry Pi**, storing
them in SQLite with CSV/JSON exports and an optional MQTT publisher.

The daemon watches for the monitor's Bluetooth LE advertisements near-continuously.
According to the official manual the monitor switches Bluetooth on **by itself for
about 2 minutes after each measurement**; when the Pi sees it, it connects, sets the
monitor clock, downloads **all** stored readings (2 users × 99), keeps only what is
new, exports everything, optionally publishes to MQTT, and disconnects. Readings stay
in the monitor's memory until overwritten, so a missed window self-heals at the next
measurement or when you press the monitor's Bluetooth/Time button.

**Full fidelity:** every response frame is preserved verbatim — a `raw_hex` column per
measurement plus a raw-frames audit table. The parsed fields (systolic / diastolic /
pulse / timestamp / user slot / AFib · IHB · MAM flags) are a convenience layer on
top, so unknown or not-yet-decoded bytes are never lost.

## ⚠️ Phone-app conflict

The BP B6 Connect accepts **only one BLE connection at a time**. If the Microlife
Connected Health+ app on your phone is open — or holds the active bond — the Pi
cannot connect. The daemon recognizes the busy device, backs off, and retries on its
next scan. **Close the app before a Pi sync.** Whether the phone's and the Pi's bonds
can coexist long-term is verified against real hardware in Phase 0 (see *Status*).

## Requirements

- Raspberry Pi 3 or newer, **Raspberry Pi OS Bookworm** (64-bit recommended).
  Bleak 3.x needs Python ≥ 3.10 and BlueZ ≥ 5.55; Bookworm ships Python 3.11.
- `bluez` on the host (installed by default on Raspberry Pi OS).
- For development: Python 3.11+ on your dev machine.
- Optional: an MQTT broker, only if you want publishing.

## Quick start — systemd (bare metal)

From a checkout of this repository on the Pi:

```bash
sudo ./deploy/install.sh            # base install (systemd path)
MQTT=1 sudo -E ./deploy/install.sh  # ...including MQTT support (aiomqtt)
sudo nano /etc/microlife-sync/config.toml   # set your device MAC / paths
sudo systemctl restart microlife-sync
```

`install.sh` creates a virtualenv in `/opt/microlife-sync`, installs the package,
creates the data directory `/var/lib/microlife-sync`, seeds
`/etc/microlife-sync/config.toml` from `deploy/config.toml.example`, and enables the
`microlife-sync.service` unit (`Restart=on-failure`).

Verify with:

```bash
journalctl -u microlife-sync -f
/opt/microlife-sync/venv/bin/microlife-sync scan      # is the monitor visible?
/opt/microlife-sync/venv/bin/microlife-sync sync --once
/opt/microlife-sync/venv/bin/microlife-sync list --last 5
```

## Quick start — Docker

The container talks to the host's BlueZ through the mounted D-Bus system-bus socket —
no privileged HCI access needed. Pair/bond the monitor **on the host** first; the
container reuses the host's bond.

```bash
cp deploy/config.toml.example deploy/config.toml   # then edit it
docker compose -f deploy/docker-compose.yml up -d --build
docker compose -f deploy/docker-compose.yml logs -f
```

The compose file uses host networking, mounts `/var/run/dbus/system_bus_socket`,
keeps the database and exports in the `microlife-data` volume
(`/var/lib/microlife-sync`), and caps memory at 192 MB (the app idles well below
60 MB RSS). If BlueZ refuses operations over the mounted socket, escalate to
`privileged: true` as a last resort.

To use the prebuilt multi-arch image instead of building locally:

```bash
docker pull ghcr.io/<owner>/microlife-sync:latest   # published on v* tags
```

## CLI

```
microlife-sync [--config PATH] [-v] <command>

  scan [--timeout S]         discover matching monitors (address, name, RSSI)
  gatt-dump [--address MAC]  dump the monitor's full GATT tree (debugging)
  sync [--once]              one scan + sync cycle, print a summary
  daemon                     watch for the monitor and sync continuously
  list [--last N]            show the N most recent stored measurements
  version                    print the version and exit
```

Exit codes: `0` success · `1` no monitor found / sync failed · `2` configuration
error · `130` interrupted (Ctrl-C). `-v` enables debug logging.

## Configuration

Config file search order: `--config PATH` → `$MICROLIFE_SYNC_CONFIG` →
`./config.toml` → `/etc/microlife-sync/config.toml`. A missing `--config` file is an
error; missing well-known locations simply fall through to defaults. See
[`deploy/config.toml.example`](deploy/config.toml.example) for every key with its
default. Highlights:

| Section / key | Meaning | Default |
|---|---|---|
| `device.name_prefix` | only match monitors whose name starts with this | `"BP"` |
| `device.mac` | pin one monitor by MAC (strongest filter) | any match |
| `device.service_uuid` | GATT service to look for | `0000fff0-…` |
| `device.layout` | force `a6` / `bp3gy` instead of auto-detect | auto |
| `device.set_clock` | set the monitor clock each session | `true` |
| `device.read_user_ids` | read user names + selected slot each session | `true` |
| `device.pair` | request bonding on connect | `false` |
| `scan.sync_cooldown` | min seconds between sync attempts | `90` |
| `scan.*_timeout` | scan/connect/command/download timeouts | see example |
| `scan.retry_attempts` | connection attempts per candidate (backoff) | `2` |
| `storage.db_path` | SQLite database | `/var/lib/microlife-sync/measurements.db` |
| `storage.csv_path` / `json_path` | export files (default: beside the DB) | — |
| `log_level` | `DEBUG` / `INFO` / `WARNING` / `ERROR` | `INFO` |
| `[mqtt]` | **publishing is off unless this section exists** | — |

Environment overrides (prefix `MICROLIFE_SYNC_`): `CONFIG`, `MAC`, `NAME_PREFIX`,
`LAYOUT`, `DB_PATH`, `CSV_PATH`, `JSON_PATH`, `MQTT_BROKER`, `MQTT_PORT`,
`MQTT_USERNAME`, `MQTT_PASSWORD`, `MQTT_TOPIC_PREFIX`, `LOG_LEVEL`.

## MQTT (optional)

Add an `[mqtt]` section to the config and install the extra
(`pip install "microlife-sync[mqtt]"`). Without the section, `aiomqtt` is never
imported and nothing MQTT-related happens. With it, each **new** measurement is
published as JSON to `<topic_prefix>/<mac>/measurement` (default
`microlife/<mac>/measurement`), plus a retained online/offline status on
`<topic_prefix>/availability`. QoS and retain are configurable. Check with:

```bash
mosquitto_sub -t 'microlife/#' -v
```

## Data

- **SQLite** `measurements` table: id, device MAC/name, user slot, measured_at,
  systolic, diastolic, pulse, afib, ihb, flag, layout, `raw_hex` (NOT NULL, unique —
  this is the dedupe key), synced_at. A `raw_frames` audit table stores every
  response frame verbatim.
- **CSV/JSON exports** are rewritten after each sync with all columns; only genuinely
  new rows appear (re-syncing never duplicates).

## Protocol reference (confirmed against Microlife's Android SDK v3.0.7 and live captures)

- GATT service `0000fff0-0000-1000-8000-00805f9b34fb`, notify `…fff1…`
  (monitor→host), write `…fff2…` (host→monitor); writes chunked to 20 bytes.
- Framing both directions: `4D <marker> <len_hi> <len_lo> <payload…> <checksum>`;
  `len` is the big-endian length after the length field, total frame = 4 + len,
  checksum = sum of preceding bytes & 0xFF. Marker `FF` = command, `3A` (`M:`) =
  response.
- Commands: get measurements `4dff000900000000000000fd52` — the trailer is six
  reserved bytes plus the user selector `FD` ("Current User"; `01`/`02` select a
  specific user), disconnect `4dff00020452`, get user id `4dff00020553`, set
  clock `4dff00080d<yr-2000><mo><dy><hh><mm><ss><chk>` (ACK payload `81`, NACK
  payload `F1`).
- Two record layouts, auto-detected per frame: **a6** (BP A6 BT style — 7-byte
  records from byte 33, packed date, flag bit) and **bp3gy** (the B6 Connect's
  layout — Microlife's SDK calls this generation "4G"; 38-byte preamble whose
  byte 3 is the history-measurement number (record count) and byte 4 the user
  slot, then 10-byte-stride records). Paged downloads and merged notifications
  are reassembled; the device-reported count is checked against what was decoded
  and incomplete downloads are logged.
- **bp3gy flag byte** (confirmed against the SDK and the symbols shown in the
  monitor's memory recall): bit 7 cuff fit ("cuffokr"), bit 6 IHB (irregular
  heartbeat), bit 5 AFIB (AFIBsens), bits 4–3 the MAM level 0–3 (Microlife
  Average Mode; MAM-icon readings arrive at level 3), bits 2–0 the G-sensor
  status (always "absent" on the B6 Connect). The full byte is stored per
  measurement.
- The monitor appears to **exclude readings that failed its cuff fit check from
  BLE downloads**: in one captured sync, the reading shown in memory recall
  without the cuff icon was absent, the device's own count excluded it, and every
  transferred record carried the cuff-fit bit.

Full details (preamble fields, complete command table) live in the `protocol.py`
module docstring.

## Attribution

Protocol knowledge and session flow were ported from these MIT-licensed projects:

- [joergmlpts/blood-pressure-monitor](https://github.com/joergmlpts/blood-pressure-monitor) — bleak-based session flow (set clock, user ids, download).
- [roabiss/HA-Microlife-BP-A6-BT](https://github.com/roabiss/HA-Microlife-BP-A6-BT) — transport-agnostic framing/command/record parsing.

Runtime dependencies: [bleak](https://pypi.org/project/bleak/) (MIT),
[tenacity](https://pypi.org/project/tenacity/) (Apache-2.0), and optionally
[aiomqtt](https://pypi.org/project/aiomqtt/) (BSD-3-Clause).

## Development

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev,mqtt]"
.venv/bin/ruff format . && .venv/bin/ruff check .
.venv/bin/mypy microlife_sync
.venv/bin/pytest --cov --cov-fail-under=85
```

All tests are hardware-free (synthetic frames + a fake BLE device). Quality gates:
ruff (lint + format), mypy strict on `microlife_sync/`, pytest with ≥85% coverage
(≥95% for `protocol`/`store`). CI runs the same gates on every push/PR
(`.github/workflows/ci.yml`) plus a multi-arch Docker build verification; `v*` tags
publish the image to GHCR.

## Status

- **Phase 1 (application): complete** — protocol, device session, monitor loop,
  store, exports, optional MQTT, CLI, config, CI and Docker/systemd packaging.
  Quality gates green: 177 tests, mypy strict, ruff lint + format, 94% coverage.
- **Phase 0b (SDK verification): complete** — Microlife's Android SDK v3.0.7
  confirmed the command set, the bp3gy record layout and the flag-bit meanings;
  findings are encoded in `protocol.py` and the tests.
- **Phase 0 (hardware verification): nearly complete** — live sync against the
  real BP B6 Connect on the Pi works (scan, GATT dump, raw capture with
  parsed-count == reported-count, clock set, user ids; the December 2026 capture
  stored 9 readings). Remaining: the phone-app/Pi bonding coexistence test and
  the manual Bluetooth/Time-button backfill test.

## License

MIT — see [LICENSE](LICENSE).