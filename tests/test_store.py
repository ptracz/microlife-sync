"""Store tests: dedupe, audit frames, ordering, context manager."""

import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from helpers import make_measurement

from microlife_sync.protocol import RecordLayout
from microlife_sync.store import Store


@pytest.fixture
def store(tmp_path: Path):
    with Store(tmp_path / "measurements.db") as s:
        yield s


def test_insert_returns_new_and_counts(store: Store) -> None:
    measurements = [
        make_measurement(120, 80, 70, datetime(2026, 3, 15, 9, 30)),
        make_measurement(121, 81, 71, datetime(2026, 3, 15, 9, 35)),
    ]
    new = store.insert_measurements("AA:BB", "BP B6", measurements)
    assert new == measurements
    assert store.count() == 2


def test_duplicate_raw_is_skipped(store: Store) -> None:
    m = make_measurement()
    assert store.insert_measurements("AA:BB", "BP", [m]) == [m]
    # Same raw bytes (even "from another device") must not be stored twice.
    assert store.insert_measurements("CC:DD", "Other", [m]) == []
    assert store.count() == 1


def test_user_slot_argument_wins_over_measurement(store: Store) -> None:
    m = make_measurement(user_slot=1)
    store.insert_measurements("AA:BB", "BP", [m], user_slot=2)
    row = store.rows()[0]
    assert row["user_slot"] == 2


def test_user_slot_falls_back_to_measurement(store: Store) -> None:
    m = make_measurement(user_slot=1)
    store.insert_measurements("AA:BB", "BP", [m])
    assert store.rows()[0]["user_slot"] == 1


def test_missing_user_slot_is_null(store: Store) -> None:
    store.insert_measurements("AA:BB", "BP", [make_measurement()])
    assert store.rows()[0]["user_slot"] is None


def test_symbol_columns_round_trip(store: Store) -> None:
    m = make_measurement(
        140, 92, 79, layout=RecordLayout.BP3GY, flag=0xF8, mam=True, afib=True, ihb=True
    )
    store.insert_measurements("AA:BB", "BP B6", [m])
    row = store.rows()[0]
    assert (row["afib"], row["ihb"], row["mam"], row["flag"]) == (1, 1, 1, 0xF8)


def test_a6_symbols_stay_null(store: Store) -> None:
    store.insert_measurements("AA:BB", "BP", [make_measurement(flag=0x80)])
    row = store.rows()[0]
    assert (row["afib"], row["ihb"], row["mam"]) == (None, None, None)


def test_legacy_database_gains_mam_column(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE measurements ("
        " id INTEGER PRIMARY KEY, device_mac TEXT NOT NULL, device_name TEXT,"
        " user_slot INTEGER, measured_at TEXT, systolic INTEGER NOT NULL,"
        " diastolic INTEGER NOT NULL, pulse INTEGER NOT NULL, afib INTEGER,"
        " ihb INTEGER, flag INTEGER, layout TEXT NOT NULL, raw_hex TEXT NOT NULL UNIQUE,"
        " synced_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO measurements (device_mac, systolic, diastolic, pulse, layout,"
        " raw_hex, synced_at) VALUES ('AA:BB', 120, 80, 70, 'bp3gy', '01', 'now')"
    )
    conn.commit()
    conn.close()
    with Store(db) as store:  # opening the database migrates the schema
        row = store.rows()[0]
        assert row["mam"] is None  # raises IndexError if the migration missed
        assert row["raw_hex"] == "01"


def test_missing_measured_at_is_stored_as_null(store: Store) -> None:
    store.insert_measurements("AA:BB", None, [make_measurement(when=None, raw=b"\x01\x02\x03")])
    row = store.rows()[0]
    assert row["measured_at"] is None
    assert row["device_name"] is None


def test_row_fields_round_trip(store: Store) -> None:
    m = make_measurement(135, 88, 72, datetime(2026, 1, 2, 3, 4), flag=0x80)
    store.insert_measurements("AA:BB", "BP B6", [m])
    row = store.rows()[0]
    assert row["device_mac"] == "AA:BB"
    assert row["device_name"] == "BP B6"
    assert (row["systolic"], row["diastolic"], row["pulse"]) == (135, 88, 72)
    assert row["measured_at"] == "2026-01-02 03:04:00"
    assert row["flag"] == 0x80
    assert row["layout"] == RecordLayout.A6.value
    assert row["raw_hex"] == m.raw.hex()
    assert row["afib"] is None
    assert row["ihb"] is None
    assert row["synced_at"]


def test_insert_raw_frames_audit(store: Store, tmp_path: Path) -> None:
    frames = [bytes([0x4D, 0x3A, i]) for i in range(3)]
    assert store.insert_raw_frames("AA:BB", frames) == 3
    conn = sqlite3.connect(tmp_path / "measurements.db")
    try:
        rows = conn.execute("SELECT device_mac, frame_hex FROM raw_frames ORDER BY id").fetchall()
    finally:
        conn.close()
    assert [r[0] for r in rows] == ["AA:BB"] * 3
    assert [r[1] for r in rows] == [f.hex() for f in frames]


def test_rows_ordered_oldest_first_nulls_last(store: Store) -> None:
    store.insert_measurements(
        "AA:BB",
        "BP",
        [
            make_measurement(when=datetime(2026, 3, 15, 9, 30), raw=b"\x01"),
            make_measurement(when=None, raw=b"\x02"),
            make_measurement(when=datetime(2026, 3, 14, 8, 0), raw=b"\x03"),
        ],
    )
    rows = store.rows()
    assert [r["raw_hex"] for r in rows] == [b"\x03".hex(), b"\x01".hex(), b"\x02".hex()]


def test_rows_limit(store: Store) -> None:
    for index in range(5):
        store.insert_measurements("AA:BB", "BP", [make_measurement(raw=bytes([index]))])
    assert len(store.rows(limit=2)) == 2
    assert len(store.rows()) == 5


def test_recent_returns_newest_first(store: Store) -> None:
    store.insert_measurements(
        "AA:BB",
        "BP",
        [
            make_measurement(when=datetime(2026, 3, 15, 9, 30), raw=b"\x01"),
            make_measurement(when=datetime(2026, 3, 16, 9, 30), raw=b"\x02"),
            make_measurement(when=datetime(2026, 3, 14, 9, 30), raw=b"\x03"),
        ],
    )
    recent = store.recent(2)
    assert [r["raw_hex"] for r in recent] == [b"\x02".hex(), b"\x01".hex()]


def test_context_manager_closes(store_path: Path) -> None:
    with Store(store_path) as s:
        s.insert_measurements("AA:BB", "BP", [make_measurement()])
    with pytest.raises(sqlite3.ProgrammingError):
        s.count()


@pytest.fixture
def store_path(tmp_path: Path) -> Path:
    return tmp_path / "nested" / "dir" / "measurements.db"
