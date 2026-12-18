"""Export tests: CSV/JSON content, atomic rewrite, store integration."""

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from helpers import make_measurement

from microlife_sync.export import COLUMNS, Exporter, row_to_dict, write_csv, write_json
from microlife_sync.store import Store


def _sample_rows() -> list[dict[str, object]]:
    return [
        {
            "id": 1,
            "device_mac": "AA:BB:CC:DD:EE:FF",
            "device_name": "BP B6 Connect",
            "user_slot": 1,
            "measured_at": "2026-03-15 09:30:00",
            "systolic": 120,
            "diastolic": 80,
            "pulse": 70,
            "afib": None,
            "ihb": None,
            "mam": None,
            "flag": 0,
            "layout": "a6",
            "raw_hex": "7850461a0f091e",
            "synced_at": "2026-03-15T10:00:00+00:00",
        }
    ]


def test_write_csv_header_and_content(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    assert write_csv(path, _sample_rows()) == 1
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == ",".join(COLUMNS)
    assert lines[1].startswith("1,AA:BB:CC:DD:EE:FF,BP B6 Connect,1,2026-03-15 09:30:00,120,80,70")


def test_writers_drop_unknown_columns(tmp_path: Path) -> None:
    rows = [{**_sample_rows()[0], "extra_column": "must be ignored"}]
    csv_path = tmp_path / "out.csv"
    json_path = tmp_path / "out.json"
    write_csv(csv_path, rows)
    write_json(json_path, rows)
    assert "must be ignored" not in csv_path.read_text(encoding="utf-8")
    assert "extra_column" not in json.loads(json_path.read_text(encoding="utf-8"))[0]


def test_write_json_content(tmp_path: Path) -> None:
    path = tmp_path / "out.json"
    assert write_json(path, _sample_rows()) == 1
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == _sample_rows()


def test_empty_exports(tmp_path: Path) -> None:
    csv_path = tmp_path / "empty.csv"
    json_path = tmp_path / "empty.json"
    assert write_csv(csv_path, []) == 0
    assert write_json(json_path, []) == 0
    assert csv_path.read_text(encoding="utf-8").splitlines() == [",".join(COLUMNS)]
    assert json.loads(json_path.read_text(encoding="utf-8")) == []


def test_writes_are_atomic(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    json_path = tmp_path / "out.json"
    write_csv(path, _sample_rows())
    write_json(json_path, _sample_rows())
    assert write_csv(path, _sample_rows() * 2) == 2
    assert write_json(json_path, _sample_rows() * 2) == 2
    # No temp files may survive, and the content is the new one.
    assert list(tmp_path.glob("*.tmp")) == []
    assert len(path.read_text(encoding="utf-8").splitlines()) == 3
    assert json.loads(json_path.read_text(encoding="utf-8")) == _sample_rows() * 2


def test_write_creates_parent_directories(tmp_path: Path) -> None:
    path = tmp_path / "deep" / "nested" / "out.csv"
    write_csv(path, _sample_rows())
    assert path.exists()


def test_row_to_dict_from_mapping() -> None:
    row = row_to_dict({"systolic": 120, "unknown": 1})
    assert row["systolic"] == 120
    assert row["diastolic"] is None
    assert "unknown" not in row


def test_exporter_dump_round_trips_store(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    csv_path = tmp_path / "m.csv"
    json_path = tmp_path / "m.json"
    with Store(db) as store:
        store.insert_measurements(
            "AA:BB",
            "BP B6",
            [
                make_measurement(when=datetime(2026, 3, 15, 9, 30), raw=b"\x01\x01"),
                make_measurement(
                    135, 88, 72, datetime(2026, 3, 16, 9, 30), raw=b"\x02\x02", flag=0x80
                ),
            ],
        )
        exporter = Exporter(csv_path, json_path)
        assert exporter.dump(store.rows()) == (2, 2)
    csv_lines = csv_path.read_text(encoding="utf-8").splitlines()
    assert len(csv_lines) == 3
    json_rows = json.loads(json_path.read_text(encoding="utf-8"))
    assert [r["systolic"] for r in json_rows] == [120, 135]
    assert [r["flag"] for r in json_rows] == [None, 0x80]  # flag unset -> NULL
    # The sqlite3.Row path must expose every export column.
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM measurements LIMIT 1").fetchone()
        assert row is not None
        assert set(row_to_dict(row)) == set(COLUMNS)
    finally:
        conn.close()
