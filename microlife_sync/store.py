"""SQLite storage for downloaded measurements (stdlib ``sqlite3`` only).

Design notes:

* Deduplication is based on the raw record bytes (``raw_hex`` is UNIQUE), so the
  same measurement synced twice is stored once, while genuinely distinct records
  are never merged.
* Every raw response frame is kept in an audit table, guaranteeing full fidelity
  even for fields that are not decoded yet.
* ``afib``/``ihb`` columns stay NULL until the flag semantics are confirmed
  against the Microlife SDK or a live capture (Phase 4 of the plan); the raw
  bits are always preserved in ``flag``/``raw_hex``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from .protocol import Measurement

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
        self._conn.commit()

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
                " systolic, diastolic, pulse, afib, ihb, flag, layout, raw_hex, synced_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    device_mac,
                    device_name,
                    user_slot if user_slot is not None else m.user_slot,
                    measured_at,
                    m.systolic,
                    m.diastolic,
                    m.pulse,
                    None,  # afib: decoded once flag semantics are confirmed
                    None,  # ihb: decoded once flag semantics are confirmed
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

    def count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS n FROM measurements").fetchone()
        return int(row["n"]) if row else 0
