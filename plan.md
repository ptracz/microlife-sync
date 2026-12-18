# Microlife BP B6 Connect → Raspberry Pi 3 auto-sync

## Context

Goal: automatically download blood-pressure measurements from a **Microlife BP B6 Connect** monitor over Bluetooth on a **Raspberry Pi 3** (headless), storing them as local files (SQLite + CSV/JSON export). Requirements added by the user:

1. **Full-fidelity capture**: every value the device stores per measurement must be downloaded and kept (sys/dia/pulse, timestamp, user slot, AFib/AFIBsens flag, and anything else present) — nothing is dropped, unknown bytes are preserved raw.
2. **MQTT is an option only**: an optional, config-driven publisher; off by default, core works without it.
3. **Android SDK is the approved reverse-engineering source** if the live protocol doesn't match what we know.
4. Every tool that must be installed is listed with what it does and how to install it (see "Tools & installation").
5. **Runnable as Docker** on the Pi 3 — Dockerfile + compose prepared alongside the bare-metal systemd path.
6. **Covered by unit tests** (protocol parsing, store/dedupe, monitor loop against a fake BLE device, export, MQTT payloads).
7. **Modern patterns & clean code**: fully typed, ruff-linted, mypy-checked, small modules, interface + dependency injection, async end-to-end.
8. **Low memory footprint** (Pi 3 has 1 GB RAM): lightweight dependencies only, no heavy frameworks, container memory limit.
9. **Library-first, no duplicated code**: use maintained libraries instead of hand-rolling; every candidate verified for quality/support (see "Library decisions").
10. **Monitor behaviour**: the application watches for the device and downloads measurements as soon as new ones are available.
11. **GitHub CI/CD**: every push/PR automatically runs unit tests (plus lint/type checks) and verifies the Docker image builds; optional GHCR publish on version tags.

The user also has the Connected Health+ app on an Android phone → the monitor accepts **only one BLE connection at a time** (app must be closed during Pi sync), and the phone is an extra debugging channel.

The user's assumption that the device **automatically enables Bluetooth to send data was verified as TRUE against the official instruction manual** — and the manual adds a critical constraint: BT switches off automatically **2 minutes** after a measurement if nothing connects (details in Research findings §1).

Repo `C:\pepe\microlife-sync` is empty; project is built from scratch reusing two MIT-licensed open-source projects and Microlife's official SDK.

## Research findings

### 1. The device
- **BP B6 Connect**: Bluetooth BP monitor with **AFIBsens** (AFib detection during measurement). Memory: **2 users × 99 readings**. Companion app: **Microlife Connected Health+**. PC software **BP Analyzer+ syncs over USB cable, not Bluetooth** (separate fallback path, out of scope; "device functions are disabled while connected to a computer").
- Manual (incl. Polish): https://www.microlife.com/support/blood-pressure/bp-b6-connect
- Product page: https://www.microlife.com/consumer-products/blood-pressure/upper-arm-automatic/bp-b6-connect

**Bluetooth behavior — VERIFIED from the official manual** (E-V11, English section p. 11, "9. Bluetooth® function operation"; text extracted from the PDF):
- **"Automatically turn on Bluetooth®: Bluetooth® will activate automatically after a measurement"** (BT symbol blinks) — the user's assumption is confirmed.
- **"Automatically turn off Bluetooth®: …after 2 minutes if a smartphone does not connect"** → the Pi must catch the advertisement within a **~2-minute window** after each measurement.
- **Manual turn-on** via the Bluetooth/Time button → enables on-demand/backfill sync; older readings stay in memory (99/user) until overwritten.
- Pairing flow with the app: app in foreground → press Bluetooth/Time → phone shows a **pairing prompt** → confirm → assign **user 1 or 2** to the app profile → *"the device will automatically exchange measurement data and date/time settings with the app. Bluetooth® turns off automatically after data exchange."*
- Status meanings: slow blink = activated/waiting for connection; not blinking = connection established; rapid blink = connection error. `Err bt` = BT self-check error (recovery: turn off BT, close app, wait 1 min, retry).

### 2. Manufacturer SDK / documentation
- Official SDKs: https://www.microlife.com/support/developers-1
  - **Bluetooth SDK for Android** "Microlife SDK-Android-V3.0.7" (110.81 MB, Android 10+), covering "Microlife Bluetooth BP monitors, thermometers, oximeters, peak flow meters" → includes the B6 Connect family. Download: `/media/6209/download/Microlife%20SDK-Android-V3.0.7-260206V1r.zip`
  - Bluetooth SDK for iOS (15.55 MB); Windows/USB SDKs for WatchBP professional lines.
  - Developer support: **dev-support@microlife.com.tw**. No public cloud API, no published GATT spec — protocol knowledge lives inside the SDK archives (docs + compiled Android classes).
- Connected Health+ has no third-party API.

### 3. Reverse-engineered BLE protocol (prior art)
Confirmed on Microlife models **BP3GY1-2N**, **BPHJE2-D (Oct 2026, reported working on a Raspberry Pi 5)**, and **BP A6 BT**. The B6 Connect is same-family; its exact UUIDs/record layout must be verified live (Phase 0) and/or confirmed against the SDK (Phase 0b).

- GATT: service `0000fff0-0000-1000-8000-00805f9b34fb`, **notify** `...fff1...` (monitor→host), **write** `...fff2...` (host→monitor). Standard 1800/1801/180a also present.
- Framing (both directions): `4D FF <len_hi> <len_lo> <payload…> <checksum>`; len = big-endian length after the length field; total frame = 4 + len; **checksum = (sum of all preceding bytes) & 0xFF** as final byte.
- Commands (hex):
  - Get measurements: `4D FF 00 09 00 00 00 00 00 00 00 FD 52`
  - Disconnect / end session: `4D FF 00 02 04 52`
  - Set clock: `4D FF 00 08 0D <yr-2000> <mo> <dy> <hh> <mm> <ss> <chk>` → ACK `4D xx 00 02 81 <chk>`
  - Get user ID: `4D FF 00 02 05 53` (patient 1 name at offset 2, patient 2 at offset 23); Set ID: `4D FF 00 18 06 FD <20 ASCII bytes> <chk>`
- Writes chunked into **20-byte** GATT writes; responses may span **multiple notifications** (99 records ≈ up to ~1 KB) → reassemble by `M:`/`4D` framing until length satisfied.
- Measurement response: byte 7 = stored-measurement count (use it to verify we parsed **all** records); two known record layouts — **auto-detect which the B6 Connect uses**:
  - *BP3GY1-2N style*: skip first 38 bytes, then 10-byte stride (8 data bytes): sys, dia, pulse, year(−2000), month, day, hour, minute + 2 trailing bytes (unused on that model — may carry AFib/flags on B6).
  - *BP A6 BT style*: records from byte 33, 7 bytes each, oldest first: sys, dia, pulse, packed date — `day=b3&0x1F`, `hour=b4&0x1F`, `month=((b4>>6)<<2)|(b3>>6)`, `minute=b5&0x3F`, `year=2000+(b6&0x7F)`; b6 bit7 = unknown flag (candidate AFib/invalid marker).
- Device behavior (B6 Connect, verified in manual §1 above): BLE turns on **automatically after each measurement**, advertises for **~2 minutes**, then switches off if nothing connects; manual activation via Bluetooth/Time button; **one connection at a time** (phone app or Pi, not both); after data exchange the device also receives date/time settings and switches BT off. (Older BP3GY1-2N needed Start held 8 s; the A6-BT HA integration re-reads at most ~once/90 s while advertising.)
- Known Pi pitfall (joergmlpts issue #5, RPi 5): device notifications can arrive **merged** (reply + ACK in one chunk) → match responses to requests tolerantly instead of asserting exact lengths; small delays between commands. Issue #2: asyncio loop mismatches on RPi 4B → keep one event loop.

### 4. Existing projects (prior art to reuse, MIT)
- **joergmlpts/blood-pressure-monitor**: `bpm_bt.py` — bleak-based, identifies monitor purely by FFF0 UUID (model-agnostic), sets clock, reads user IDs, downloads to SQLite, CLI+GUI. Users ran it on Pi 4B/5. Reference: https://raw.githubusercontent.com/joergmlpts/blood-pressure-monitor/master/bpm_bt.py
- **roabiss/HA-Microlife-BP-A6-BT**: `custom_components/microlife_bp/protocol.py` — cleanest transport-agnostic framing/commands/records implementation + session-end and set-clock. Source to port the parser from.
- Neither is B6-Connect-specific; no public project covers it yet.

### 5. Raspberry Pi 3 feasibility
- Pi 3/3B+/3A+ have built-in BLE 4.1/4.2 (BCM2837); BlueZ on Raspberry Pi OS supports GATT client ops. **bleak 3.x requires Python ≥ 3.10 → use Raspberry Pi OS Bookworm (Python 3.11, BlueZ 5.6x)**; Bullseye (3.9) is not supported by current bleak.
- bleak's D-Bus backend (dbus-fast) ships prebuilt ARM wheels; verify at install time — fallback: build from source (needs Rust) or run 64-bit Pi OS (aarch64 wheels).
- Deployment: **systemd system service** (avoids D-Bus/polkit issues with org.bluez) **or Docker container** with the host D-Bus socket mounted (both covered below).
- Pi 3 is idle most of the time: continuous scanning + on-advertisement sync is cheap; app targets RSS < 60 MB.

### 6. Library decisions (verified on PyPI, 2026-12-10)
| Library | Verified status | Decision |
|---|---|---|
| **bleak** 3.1.0 (2026-11-07) | Actively maintained (steady 2025–2026 releases), MIT, Python ≥3.10, BlueZ ≥5.55 backend, de-facto standard (used by Home Assistant) | **USE** — the only BLE dependency; async-native |
| **aiomqtt** 2.5.1 (2026-03-05) over **paho-mqtt** 2.2.0 (2026-11-04) | Both actively maintained; aiomqtt = idiomatic asyncio wrapper (BSD-3, typed, provenance-attested releases); paho = Eclipse, "Production/Stable", typed | **USE as optional extra `[mqtt]`** — avoids hand-writing callback/threading glue; lazily imported |
| **tenacity** 9.2.1 (2026-10-07) | Actively maintained, Apache-2.0, **zero runtime deps**, typed | **USE** — retry/backoff for BLE sessions & scan loop instead of hand-rolled duplication |
| bluepy / pybluez | Stale / effectively unmaintained | **REJECT** |
| SQLAlchemy / any ORM | Overkill for a 2-table store; RAM + dep bloat on Pi 3 | **REJECT** — stdlib `sqlite3` + small repository class |
| pydantic / pydantic-settings | Native binary wheels, heavier RAM, unnecessary for ~15 typed fields | **REJECT** — stdlib `dataclasses(slots=True)` + `tomllib` |
| typer / click | CLI sugar libraries | **REJECT** — stdlib `argparse` subcommands suffice; keeps image lean |
| pyyaml / tomli-w | Config/serialization libs | **REJECT** — stdlib `tomllib` (read), `json`, `csv` |

### Open risks (resolved in Phase 0/0b)
1. B6 Connect UUIDs/record layout differ from prior models → live GATT dump + raw capture; parser supports both known layouts and keeps raw bytes regardless.
2. **Bonding/coexistence**: the manual's pairing flow shows a phone pairing prompt → verify whether the device keeps the phone's bond and still allows a Pi bond + connection (some devices keep only one bond). If exclusive: app and Pi must take turns (close app during Pi sync; document re-pair steps). Test with both phone and Pi in Phase 0.
3. **2-minute window**: if the Pi misses the window (offline/busy), readings stay in device memory; user presses the Bluetooth/Time button to re-open the window → daemon must support manual-trigger backfill sync.
4. Full field list (AFib etc.) uncertain → Android SDK data model is authoritative; raw capture guarantees nothing is lost meanwhile.

## Tools & installation

### On the Raspberry Pi (Raspberry Pi OS **Bookworm**, headless)
| Tool | What it is / does | Install |
|---|---|---|
| `bluez` (+`btmon`) | Linux Bluetooth stack; enables BLE GATT client. `btmon` sniffs all Bluetooth traffic for debugging | `sudo apt install -y bluez` |
| `python3` (≥3.10), `python3-pip`, `python3-venv` | Runtime + isolated package env (Bookworm's pip is PEP-668-managed, so a venv is required; Bookworm = Python 3.11, required by bleak 3.x) | `sudo apt install -y python3 python3-pip python3-venv` |
| `bleak` 3.1 (Python lib) | Async Bluetooth LE client — scan/connect/read/write/notify GATT via BlueZ D-Bus; MIT, actively maintained (verified) | `venv/bin/pip install bleak` |
| `tenacity` 9.2 (Python lib) | Retry/backoff decorators for BLE session & scan loop; Apache-2.0, zero deps, maintained (verified) | installed with the package (`pip install .`) |
| `aiomqtt` 2.5 + `paho-mqtt` 2.2 (Python libs, **optional**) | MQTT client for the optional publisher (aiomqtt = asyncio wrapper over paho; both maintained, verified) | `venv/bin/pip install aiomqtt` |
| `git` | Clone/pull this repo on the Pi | `sudo apt install -y git` |
| `sqlite3` | CLI to inspect the measurements DB over SSH | `sudo apt install -y sqlite3` (usually preinstalled) |
| `mosquitto-clients` (**optional**) | `mosquitto_sub` to verify MQTT messages during testing | `sudo apt install -y mosquitto-clients` |
| Docker Engine + compose plugin (**container mode**) | Runs the sync app as a container against the host's BlueZ via the D-Bus socket | `curl -fsSL https://get.docker.com \| sh` (or `sudo apt install -y docker.io docker-compose-v2`) |
| `systemd` | Runs the sync daemon as a service in bare-metal mode (preinstalled) | — |
| *Fallback only:* `python3-dev`, `build-essential` (+ Rust via rustup) | Compile dbus-fast (bleak's D-Bus backend) from source **only if** no prebuilt ARM wheel matches — check during install; 64-bit Pi OS makes this unnecessary | `sudo apt install -y python3-dev build-essential` |

### On the dev machine (Windows PC) — only for Phase 0b SDK inspection, if needed
| Tool | What it is / does | Install |
|---|---|---|
| 7-Zip | Extracts the 110 MB Microlife SDK zip | `winget install -e --id 7zip.7zip` |
| OpenJDK 21 | Java runtime required by jadx | `winget install -e --id Microsoft.OpenJDK.21` |
| jadx | Decompiles the SDK's `.class`/AAR files to readable Java so we can read Microlife's actual BLE protocol code (UUIDs, command bytes, measurement data model with all fields) | `winget search jadx` → install if present, else download `jadx-*.zip` from https://github.com/skylot/jadx/releases, unzip, run `bin\jadx.bat` |
| (optional) Android Studio / `apkanalyzer` | Only if we ever inspect the Connected Health+ APK itself instead of the SDK | not planned |
| GitHub CLI `gh` (**optional**) | Creates the GitHub repo and pushes it from the terminal for CI setup | `winget install -e --id GitHub.cli` |

Dev tooling (pytest, pytest-asyncio, coverage, ruff, mypy) lives in the project venv via `pip install -e .[dev]` — no system-wide installs on the dev machine. Nothing else is required; the app's runtime dependencies are only `bleak` + `tenacity` (+ `aiomqtt`/`paho-mqtt` when MQTT is enabled).

## Implementation plan

### Phase 0 — Device verification on the Pi (hardware needed, ~1–2 h)
1. Install Pi tools (table above), create venv, `pip install bleak tenacity` (later `pip install -e .[dev,mqtt]` from the repo).
2. `microlife-sync scan`: take a measurement on the monitor, confirm it advertises automatically; record advertised name/MAC; **time the advertisement window (manual says ~2 min)**.
3. `microlife-sync gatt-dump`: connect and dump the full GATT tree → confirm `FFF0/FFF1/FFF2` or discover differences.
4. Raw experiment: subscribe FFF1, write the get-measurements frame (20-byte chunks) to FFF2, **capture the complete raw response bytes** → determine record layout/stride, verify parsed count == reported count (byte 7), inspect candidate flag bytes (AFib/user). Test set-clock + disconnect frames. If writes fail with auth/encryption errors → bond via `bluetoothctl` and retry.
5. **Coexistence test**: pair the monitor with the Connected Health+ app on the phone, then separately with the Pi; determine whether both bonds can coexist and whether the Pi can connect while the phone is bonded. Document the operational rule (e.g., "close app before Pi sync" or re-pair steps).
6. **Manual-trigger/backfill test**: press the Bluetooth/Time button with the daemon running and no phone nearby → confirm the Pi detects it within the window and downloads older stored readings.

### Phase 0b — Android SDK reverse-engineering (if Phase 0 leaves questions, or to confirm the full field list)
1. Download `Microlife SDK-Android-V3.0.7-260206V1r.zip` from https://www.microlife.com/support/developers-1 (dev-machine tools above).
2. Extract; read any bundled PDF/CHM docs for the BLE protocol of current-gen monitors.
3. Decompile the SDK's Android library (jadx) → grep for `fff0`/`fff1`/`fff2`, `0x4D` framing, and the measurement data model → authoritative list of **all fields** the device provides (AFib flag, user slot, IHB, etc.) and exact record encoding for the B6 generation.
4. If docs/classes are inconclusive: email dev-support@microlife.com.tw, and/or capture the Connected Health+ app's BLE traffic from the Android phone (developer-options btsnoop log; replay frames against the device).
5. Encode findings in `protocol.py` and tests.

### Phase 1 — Sync application (Python package in this repo)

Architecture: async, layered, dependency-injected. `protocol.py` is pure functions (no I/O → trivially unit-testable); `device.py` defines a `BleDevice` interface (`typing.Protocol`) with a bleak-backed implementation, so the monitor loop is tested against a `FakeBleDevice` without hardware; `monitor.py` orchestrates watch→sync; `store.py`/`export.py`/`mqtt.py` are small single-purpose modules. Quality gates: full type hints (mypy strict), ruff lint + format, `dataclasses(slots=True)`, structured logging, graceful SIGTERM shutdown, single event loop, no global mutable state.

```
microlife_sync/
  __main__.py   # python -m microlife_sync
  protocol.py   # pure functions: 4D FF framing + checksum, command constants, BOTH record layouts +
                # auto-detect, multi-notification reassembly (incl. merged replies), completeness
                # check vs reported count; raw record bytes always retained
  device.py     # BleDevice protocol (interface) + BleakDevice impl: scan → connect → subscribe FFF1 →
                # set clock → get measurements (paged) → get user IDs → disconnect; tolerant response
                # matching, timeouts, tenacity retry/backoff, busy-device detection; MUST react inside
                # the ≤2-min post-measurement advertisement window (manual: BT off after 2 min without
                # connection) and support manual-trigger syncs (Bluetooth/Time button press)
  monitor.py    # service loop: near-continuous scan (FFF0/name filter) → on advertisement open session →
                # download all records → diff against store (new = unknown raw hash / later timestamp) →
                # store + export + (optionally) publish per new measurement → disconnect;
                # re-read throttle ~90 s; missed windows self-heal at next measurement or button press
  store.py      # SQLite repository: measurements(id, device_mac, user_slot, measured_at, sys, dia, pulse, afib,
                #          ihb, raw_hex NOT NULL, synced_at) + raw_frames audit table; dedupe by raw hash;
                #           optional one-time import of joergmlpts bpm.db / Microlife app exports
  export.py     # CSV + JSON export of ALL columns after each sync (append CSV, rewrite JSON), streamed
  mqtt.py       # OPTIONAL publisher (aiomqtt, lazily imported): enabled only when [mqtt] config section
                # exists; publishes JSON per new measurement to configurable topic
                # (default microlife/<mac>/measurement) + online/offline availability topic
  config.py     # TOML (/etc/microlife-sync/config.toml or ./config.toml, stdlib tomllib) + env overrides:
                # device filter, scan intervals, export paths, optional [mqtt] broker/topic/credentials
  cli.py        # argparse subcommands: scan | gatt-dump | sync --once | daemon | list --last N | version
tests/
  test_protocol.py   # framing, checksum, both record layouts, paging, merged notifications
                     # (fixtures: synthetic frames per documented layouts — no real patient data)
  test_store.py      # dedupe, completeness check, import
  test_monitor.py    # FakeBleDevice: advertisement → session → new-measurement detection → export/mqtt calls
  test_export.py  test_mqtt.py  test_config.py
pyproject.toml   # runtime deps: bleak, tenacity; extras: [mqtt] = aiomqtt; [dev] = pytest, pytest-asyncio,
                 # coverage, ruff, mypy; entry point microlife-sync
README.md        # setup (systemd + Docker), phone-app conflict note, protocol reference + MIT attributions
.github/workflows/ci.yml   # CI: lint + typecheck + unit tests + Docker build verification (Phase 1b)
deploy/
  Dockerfile  docker-compose.yml  microlife-sync.service  install.sh
```
- Knowledge ported from roabiss `protocol.py` (frame parsing) and joergmlpts `bpm_bt.py` (session flow) — both MIT, attribution kept in README. Where a maintained library exists (bleak, tenacity, aiomqtt) it is used instead of re-implementing.
- **Memory discipline**: runtime deps are only bleak (+dbus-fast), tenacity, and optionally aiomqtt/paho — all light; no ORM, no pydantic, no pandas; exports stream row-by-row; SQLite default journal; idle RSS target < 60 MB.
- **Full fidelity guarantee**: every response frame stored raw (`raw_hex` per record + audit table); parsed fields are a convenience layer on top — so even an unknown AFib/flag byte is preserved and decodable later.

### Phase 1b — CI/CD (GitHub Actions)
- `.github/workflows/ci.yml` on every push/PR to `main`:
  - **quality** job (matrix Python 3.11/3.12/3.13, ubuntu-latest): `pip install -e .[dev,mqtt]` → `ruff check .`, `ruff format --check .`, `mypy microlife_sync` (strict), `pytest --cov --cov-fail-under=85`. All tests are hardware-free (FakeBleDevice + synthetic frames). pip caching via `actions/setup-python`.
  - **docker** job: `docker/setup-buildx-action` + `docker/setup-qemu-action` → `docker/build-push-action` with `platforms: linux/amd64,linux/arm64,linux/arm/v7`, `push: false` (build-only verification, GitHub-Actions layer cache) → smoke test `docker run --rm microlife-sync version` to prove the image and entry point work. (QEMU makes arm builds slower; trim the matrix to amd64+arm/v7 on PRs if it becomes painful.)
  - **release** job (only on `v*` tags, optional): same buildx matrix with `push: true` to **GHCR** (`ghcr.io/<owner>/microlife-sync`) using `GITHUB_TOKEN` → the Pi can pull a ready multi-arch image instead of building locally.
- Repo bootstrap at implementation time: create the GitHub repo and push (`gh repo create microlife-sync --private --source . --push`, or manual), then mark **quality** + **docker** as required status checks on `main`.
- No CI-specific software to install locally — runners are GitHub-provided; the only optional local tool is the GitHub CLI (see dev-machine table).

### Phase 2 — Automation on the Pi (monitor daemon)
- The daemon **monitors** BLE advertisements near-continuously (mandatory — the monitor only advertises ~2 min after a measurement or a manual Bluetooth/Time press). On detection: connect → set clock if drifted → download **all** records (paged) → verify count → diff against DB → store/export/(optionally publish MQTT) the **new** records → disconnect. If connection refused (phone holds it) back off and retry; structured logs. Missed windows are self-healing: readings persist in device memory (99/user) and are picked up at the next measurement or manual button press.
- Two deployment modes, same code and config:
  - **systemd system service** (root or bluez-capable user), `Restart=on-failure` — `deploy/microlife-sync.service` via `deploy/install.sh`.
  - **Docker container** — see Phase 2b.

### Phase 2b — Docker packaging (Pi 3)
- **Image**: single-stage `python:3.11-slim` (multi-arch: `linux/arm/v7` for 32-bit Pi OS, `linux/arm64` for 64-bit), `PYTHONUNBUFFERED=1`, non-root user, `pip install .[mqtt]` (extra dropped when MQTT unused), `CMD ["microlife-sync", "daemon"]`. All deps are pure-Python/lightweight wheels → no build stage needed.
- **BLE from the container**: bleak talks to the host's BlueZ through the D-Bus **system bus socket** — no HCI/privileged access needed:

```yaml
# deploy/docker-compose.yml
services:
  microlife-sync:
    build: ..                      # or image: microlife-sync:latest
    container_name: microlife-sync
    network_mode: host             # simplest; BLE itself flows over the D-Bus socket
    volumes:
      - /var/run/dbus/system_bus_socket:/var/run/dbus/system_bus_socket
      - ./config.toml:/app/config.toml:ro
      - microlife-data:/var/lib/microlife-sync
    restart: unless-stopped
    mem_limit: 192m                # Pi 3 has 1 GB total; app targets RSS < 60 MB
volumes:
  microlife-data: {}
```

  If BlueZ refuses operations over the mounted socket, escalate to `privileged: true` (last resort; documented).
- **Build**: on the Pi via `docker compose up -d --build` (native arm/v7), or cross-build from a dev PC via `docker buildx build --platform linux/arm/v7`.
- **Host prerequisites**: Raspberry Pi OS Bookworm (BlueZ ≥ 5.55), Docker Engine installed, monitor bonded with the **host** BlueZ (pairing happens on the host; the container reuses it).
- The bare-metal systemd path stays supported and tested side by side.

### Phase 3 — Data consumption
- SQLite at `/var/lib/microlife-sync/measurements.db`; CSV/JSON exports updated after each sync; `microlife-sync list --last 20` for SSH checks.
- MQTT optional: add `[mqtt]` to config + `pip install aiomqtt`; verify with `mosquitto_sub -t 'microlife/#' -v`.

### Phase 4 — Optional extensions (later)
- AFib/IHB flag decoding & display once confirmed via SDK/live capture; per-user attribution and 28-day averages; Home Assistant/MQTT discovery; upstream findings to joergmlpts/roabiss repos.

## Verification (end-to-end)
1. Phase 0: scan shows the monitor advertising automatically after a measurement and the window lasts ~2 min (matches manual); GATT dump confirms UUIDs; raw download parses with **parsed count == device-reported count** and values match the device screen; bonding/coexistence rule documented (phone vs Pi); manual Bluetooth/Time-button trigger syncs older readings.
2. `microlife-sync sync --once` populates SQLite with all fields + `raw_hex`; second run adds no duplicates; CSV/JSON contain every column.
3. Set-clock keeps timestamps correct (new measurement on device vs Pi clock).
4. MQTT option: with `[mqtt]` configured and broker running, each new measurement appears via `mosquitto_sub`; without the section, nothing MQTT-related is imported or attempted.
5. Reboot Pi → service auto-starts → take a measurement (phone app closed) → row appears in DB/CSV (and MQTT, if enabled) within ~1–2 min unattended.
6. Quality gates: `ruff check .` + `ruff format --check .` clean; `mypy microlife_sync` (strict) clean; `pytest --cov` passes with **≥85% coverage** (protocol/store ≥95%) — framing, checksum, both record layouts, paging/merged notifications, dedupe, completeness, monitor loop with FakeBleDevice, export, MQTT payloads, config.
7. Docker mode on the Pi: `docker compose up -d --build` → container sees the adapter (D-Bus socket mounted) → the same end-to-end test as item 5 passes inside the container; `docker stats` shows RSS well under the 192 MB limit.
8. CI/CD: push to GitHub → Actions run green on the push/PR (ruff, mypy strict, pytest with coverage ≥85%, multi-arch Docker build + `version` smoke test); pushing a `v*` tag publishes the image to GHCR and it can be pulled/run on the Pi.

## Sources
- https://github.com/joergmlpts/blood-pressure-monitor (README, bpm_bt.py, issues #2/#5, commits)
- https://github.com/roabiss/HA-Microlife-BP-A6-BT (README, protocol.py)
- https://www.microlife.com/support/developers-1 (official SDKs, dev-support email)
- https://www.microlife.com/consumer-products/blood-pressure/upper-arm-automatic/bp-b6-connect
- https://www.microlife.com/support/blood-pressure/bp-b6-connect (manuals, BPA+ download)
- https://www.microlife.com/technologies/connect (Connected Health+, supported devices)
- https://www.microlife.com/technologies/connect/bpaplus (BP Analyzer+ = USB sync)
- https://pypi.org/project/bleak/ · https://pypi.org/project/aiomqtt/ · https://pypi.org/project/paho-mqtt/ · https://pypi.org/project/tenacity/ (library verification, 2026-12-10)