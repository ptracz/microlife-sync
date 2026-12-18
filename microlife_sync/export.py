"""CSV/JSON export of stored measurements.

Both files are rewritten atomically from the database after every sync. The
database holds at most a few thousand rows (99 per user per monitor), and
rewriting is idempotent - unlike incremental CSV appends it cannot duplicate or
lose rows after a crash. Rows are serialized one at a time to keep memory use
low on the Raspberry Pi 3.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

COLUMNS: tuple[str, ...] = (
    "id",
    "device_mac",
    "device_name",
    "user_slot",
    "measured_at",
    "systolic",
    "diastolic",
    "pulse",
    "afib",
    "ihb",
    "mam",
    "flag",
    "layout",
    "raw_hex",
    "synced_at",
)


def row_to_dict(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    """Convert a DB row to an ordered dict with the export columns."""
    if isinstance(row, sqlite3.Row):
        keys = row.keys()  # `in` on a Row tests values, not keys
        return {name: row[name] for name in COLUMNS if name in keys}
    return {name: row.get(name) for name in COLUMNS}


def write_csv(path: Path, rows: Iterable[Mapping[str, Any]]) -> int:
    """Rewrite ``path`` as CSV; returns the number of written rows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    count = 0
    with tmp.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(COLUMNS), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
            count += 1
    tmp.replace(path)
    return count


def write_json(path: Path, rows: Iterable[Mapping[str, Any]]) -> int:
    """Rewrite ``path`` as a JSON array, streamed row by row; returns row count.

    Rows are projected onto :data:`COLUMNS` (missing keys become ``null``), so
    both exports always share the same schema - like the CSV writer's
    ``extrasaction="ignore"``.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    count = 0
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write("[\n")
        first = True
        for row in rows:
            if not first:
                handle.write(",\n")
            first = False
            projected = {name: row.get(name) for name in COLUMNS}
            handle.write(json.dumps(projected, ensure_ascii=False))
            count += 1
        handle.write("\n]\n" if count else "]\n")
    tmp.replace(path)
    return count


class Exporter:
    """Writes CSV and JSON exports from the store after each sync."""

    def __init__(self, csv_path: Path, json_path: Path) -> None:
        self.csv_path = csv_path
        self.json_path = json_path

    def dump(self, rows: list[sqlite3.Row]) -> tuple[int, int]:
        """Rewrite both export files; returns (csv_rows, json_rows)."""
        dicts = [row_to_dict(row) for row in rows]
        return write_csv(self.csv_path, dicts), write_json(self.json_path, dicts)
