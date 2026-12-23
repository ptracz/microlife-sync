"""SQLite storage for downloaded measurements (stdlib ``sqlite3`` only).

Design notes:

* Deduplication is based on the raw record bytes (``raw_hex`` is UNIQUE), so the
  same measurement synced twice is stored once, while genuinely distinct records
  are never merged.
* Every raw response frame is kept in an audit table, guaranteeing full fidelity
  even for fields that are not decoded yet.
* ``mam``/``afib``/``ihb`` are decoded from the bp3gy flag byte (matched against
  the symbols shown in the monitor's memory recall); they stay NULL for layouts
  or records without such an indication. Raw bits are always preserved in
  ``flag``/``raw_hex``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .protocol import Measurement, UserIds

SCHEMA = """
CREATE TABLE IF NOT EXISTS measurements (
    id INTEGER PRIMARY KEY,
    device_mac TEXT NOT NULL,
    device_name TEXT,
    user_slot INTEGER,
    measured_at TEXT,
    systolic INTEGER NOT NULL,
    diastolic INTEGER NOT NULL,
    pulse INTEGER NOT NULL,
    afib INTEGER,
    ihb INTEGER,
    mam INTEGER,
    flag INTEGER,
    layout TEXT NOT NULL,
    raw_hex TEXT NOT NULL UNIQUE,
    synced_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_measurements_measured_at ON measurements (measured_at);
CREATE INDEX IF NOT EXISTS idx_measurements_device_mac ON measurements (device_mac);
CREATE TABLE IF NOT EXISTS raw_frames (
    id INTEGER PRIMARY KEY,
    device_mac TEXT NOT NULL,
    received_at TEXT NOT NULL,
    frame_hex TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    user_slot INTEGER PRIMARY KEY,
    name TEXT,
    age INTEGER,
    updated_at TEXT NOT NULL
);
"""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Store:
    """Small repository around the SQLite database."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after a database was first created."""
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(measurements)")}
        if "mam" not in columns:
            self._conn.execute("ALTER TABLE measurements ADD COLUMN mam INTEGER")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def insert_measurements(
        self,
        device_mac: str,
        device_name: str | None,
        measurements: Sequence[Measurement],
        *,
        user_slot: int | None = None,
    ) -> list[Measurement]:
        """Insert measurements, skipping duplicates; return only the new ones."""
        synced_at = _utc_now()
        new: list[Measurement] = []
        for m in measurements:
            measured_at = m.measured_at.isoformat(sep=" ") if m.measured_at else None
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO measurements ("
                " device_mac, device_name, user_slot, measured_at,"
                " systolic, diastolic, pulse, afib, ihb, mam, flag, layout, raw_hex, synced_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    device_mac,
                    device_name,
                    user_slot if user_slot is not None else m.user_slot,
                    measured_at,
                    m.systolic,
                    m.diastolic,
                    m.pulse,
                    m.afib,
                    m.ihb,
                    m.mam,
                    m.flag,
                    m.layout.value,
                    m.raw.hex(),
                    synced_at,
                ),
            )
            if cursor.rowcount:
                new.append(m)
        self._conn.commit()
        return new

    def insert_raw_frames(self, device_mac: str, frames: Iterable[bytes]) -> int:
        """Audit-log raw response frames; returns the number of stored frames."""
        received_at = _utc_now()
        count = 0
        for frame in frames:
            self._conn.execute(
                "INSERT INTO raw_frames (device_mac, received_at, frame_hex) VALUES (?, ?, ?)",
                (device_mac, received_at, frame.hex()),
            )
            count += 1
        self._conn.commit()
        return count

    def rows(self, limit: int | None = None) -> list[sqlite3.Row]:
        """All stored rows, oldest measurement first (optionally limited)."""
        query = "SELECT * FROM measurements ORDER BY measured_at IS NULL, measured_at, id"
        params: tuple[int, ...] = ()
        if limit is not None:
            query += " LIMIT ?"
            params = (int(limit),)
        return list(self._conn.execute(query, params))

    def recent(self, limit: int = 20) -> list[sqlite3.Row]:
        """The ``limit`` most recent rows."""
        query = (
            "SELECT * FROM measurements ORDER BY measured_at IS NULL, "
            "measured_at DESC, id DESC LIMIT ?"
        )
        return list(self._conn.execute(query, (int(limit),)))

    def save_users(self, user_ids: UserIds) -> int:
        """Upsert the user profiles the monitor reported; returns rows written.

        The monitor's current answer wins: fields it did not report (or reported
        as "unset") are stored as NULL.
        """
        updated_at = _utc_now()
        count = 0
        for slot in sorted(set(user_ids.names) | set(user_ids.ages)):
            self._conn.execute(
                "INSERT INTO users (user_slot, name, age, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_slot) DO UPDATE SET"
                " name = excluded.name, age = excluded.age, updated_at = excluded.updated_at",
                (slot, user_ids.names.get(slot), user_ids.ages.get(slot), updated_at),
            )
            count += 1
        self._conn.commit()
        return count

    def users(self) -> list[sqlite3.Row]:
        """The stored user profiles (names/ages), ordered by slot."""
        return list(self._conn.execute("SELECT * FROM users ORDER BY user_slot"))

    def user_name(self, user_slot: int) -> str | None:
        """The stored name for one user slot, or None when unset/unknown."""
        row = self._conn.execute(
            "SELECT name FROM users WHERE user_slot = ?", (int(user_slot),)
        ).fetchone()
        if row is None or row["name"] is None:
            return None
        return str(row["name"])

    def averages(self, days: int, *, user_slot: int | None = None) -> list[sqlite3.Row]:
        """Per-user averages over the measurements of the last ``days`` days.

        The window is relative to the local clock - the same naive-local
        convention ``measured_at`` is stored in. Rows without a user slot are
        grouped under NULL.
        """
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        query = (
            "SELECT user_slot, COUNT(*) AS n,"
            " AVG(systolic) AS avg_systolic, AVG(diastolic) AS avg_diastolic,"
            " AVG(pulse) AS avg_pulse,"
            " MIN(measured_at) AS first_at, MAX(measured_at) AS last_at"
            " FROM measurements WHERE measured_at >= ?"
        )
        if user_slot is None:
            params: tuple[object, ...] = (cutoff,)
        else:
            query += " AND user_slot = ?"
            params = (cutoff, int(user_slot))
        return list(self._conn.execute(query + " GROUP BY user_slot", params))

    def count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS n FROM measurements").fetchone()
        return int(row["n"]) if row else 0
