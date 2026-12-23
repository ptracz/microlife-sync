"""Protocol tests: framing, checksums, both record layouts, paging, user ids.

Frame vectors marked "ground truth" come from the reference implementations
(see the attribution in ``protocol.py``) and must never change.
"""

from dataclasses import FrozenInstanceError
from datetime import datetime

import pytest
from helpers import (
    DEFAULT_WHEN,
    a6_frame,
    a6_record,
    ack_frame,
    bp3gy_frame,
    bp3gy_record,
    response_frame,
    user_id_frame,
)

from microlife_sync.protocol import (
    HEADER_LENGTH,
    MAX_WRITE_LEN,
    FrameParser,
    Measurement,
    MeasurementsReport,
    ProtocolError,
    RecordLayout,
    build_command,
    checksum,
    cmd_disconnect,
    cmd_get_measurements,
    cmd_get_user_id,
    cmd_set_clock,
    detect_layout,
    is_ack,
    merge_reports,
    parse_a6_frame,
    parse_bp3gy_frame,
    parse_measurements,
    parse_user_ids,
    split_writes,
    verify_frame,
)

# --- checksums and command building --------------------------------------------------


def test_checksum_is_byte_sum_mod_256() -> None:
    assert checksum(b"") == 0
    assert checksum(bytes([1, 2, 3])) == 6
    assert checksum(bytes([0xFF, 0x02])) == 0x01


def test_cmd_get_measurements_ground_truth() -> None:
    # Vector published by both reference implementations and byte-identical to
    # Microlife's SDK "4G" readAllHistory frame: header + command(0x00) +
    # reserved(00*6) + user selector(0xFD = "Current User") + checksum(0x52).
    assert cmd_get_measurements() == bytes.fromhex("4dff000900000000000000fd52")


def test_cmd_disconnect_ground_truth() -> None:
    assert cmd_disconnect() == bytes.fromhex("4dff00020452")


def test_cmd_get_user_id_ground_truth() -> None:
    assert cmd_get_user_id() == bytes.fromhex("4dff00020553")


def test_cmd_set_clock_encodes_year_minus_2000() -> None:
    now = datetime(2026, 12, 11, 8, 30, 5)
    body = bytes([0x4D, 0xFF, 0x00, 0x08, 0x0D, 26, 12, 11, 8, 30, 5])
    assert cmd_set_clock(now) == body + bytes([sum(body) & 0xFF])


def test_build_command_frame_shape() -> None:
    frame = build_command(0x0D, b"\x01\x02")
    assert frame[0] == 0x4D  # FRAME_START
    assert frame[1] == 0xFF  # request marker
    length = (frame[2] << 8) | frame[3]
    assert length == len(frame) - HEADER_LENGTH  # payload + checksum
    assert frame[4] == 0x0D
    assert frame[-1] == checksum(frame[:-1])


def test_split_writes_respects_chunk_size() -> None:
    frame = bytes(range(97))  # 97 bytes -> 5 chunks
    chunks = list(split_writes(frame))
    assert all(len(chunk) <= MAX_WRITE_LEN for chunk in chunks)
    assert b"".join(chunks) == frame
    assert list(split_writes(b"short")) == [b"short"]


def test_is_ack_shape() -> None:
    assert is_ack(ack_frame()) is True
    assert is_ack(a6_frame([a6_record()])) is False
    assert is_ack(bytes([0x4D, 0x3A, 0x00, 0x02, 0x00, 0x00])) is False  # wrong payload


# --- verify_frame -------------------------------------------------------------------


def test_verify_frame_accepts_valid_frame() -> None:
    frame = ack_frame()
    assert verify_frame(frame) == frame


def test_verify_frame_rejects_bad_checksum() -> None:
    frame = bytearray(ack_frame())
    frame[-1] ^= 0xFF
    with pytest.raises(ProtocolError, match="checksum"):
        verify_frame(bytes(frame))


def test_verify_frame_rejects_short_and_wrong_start() -> None:
    with pytest.raises(ProtocolError):
        verify_frame(b"\x4d\x3a")
    with pytest.raises(ProtocolError):
        verify_frame(bytes([0x00, 0x3A, 0x00, 0x02, 0x81, 0x00]))


# --- FrameParser ---------------------------------------------------------------------


def test_parser_single_chunk() -> None:
    frame = a6_frame([a6_record()])
    parser = FrameParser()
    assert parser.feed(frame) == [frame]


def test_parser_reassembles_byte_by_byte() -> None:
    frame = a6_frame([a6_record(), a6_record(130, 85, 75)])
    parser = FrameParser()
    frames: list[bytes] = []
    for index in range(len(frame)):
        frames.extend(parser.feed(frame[index : index + 1]))
    assert frames == [frame]


def test_parser_handles_merged_and_partial_frames() -> None:
    first = a6_frame([a6_record()])
    second = ack_frame()
    parser = FrameParser()
    # Two complete frames plus the start of a third arrive in one notification.
    assert parser.feed(first + second + first[:6]) == [first, second]
    assert parser.feed(first[6:]) == [first]


def test_parser_drops_leading_stray_bytes() -> None:
    frame = ack_frame()
    parser = FrameParser()
    assert parser.feed(bytes([0x00, 0x01, 0x02]) + frame) == [frame]
    assert parser.feed(bytes([0x09])) == []  # stray bytes alone yield nothing
    assert parser.feed(frame) == [frame]


def test_parser_drops_invalid_checksum_frame_but_continues(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad = bytearray(ack_frame())
    bad[-1] ^= 0xFF
    good = a6_frame([a6_record()])
    parser = FrameParser()
    with caplog.at_level("WARNING", logger="microlife_sync.protocol"):
        assert parser.feed(bytes(bad) + good) == [good]
    assert "dropping invalid frame" in caplog.text


def test_parser_resynchronises_on_zero_length_frame() -> None:
    good = ack_frame()
    parser = FrameParser()
    assert parser.feed(bytes([0x4D, 0x3A, 0x00, 0x00]) + good) == [good]


def test_parser_reset_drops_buffer() -> None:
    frame = ack_frame()
    parser = FrameParser()
    assert parser.feed(frame[:3]) == []
    parser.reset()
    assert parser.feed(frame) == [frame]


# --- a6 layout -----------------------------------------------------------------------


def test_parse_a6_frame_round_trip() -> None:
    rec1 = a6_record(120, 80, 70, datetime(2026, 3, 15, 9, 30))
    rec2 = a6_record(135, 88, 72, datetime(2025, 12, 31, 23, 59))
    frame = a6_frame([rec1, rec2])
    report = parse_a6_frame(frame)
    assert report.layout is RecordLayout.A6
    assert report.reported_count == 2
    assert report.invalid_records == 0
    assert report.complete is True
    assert report.raw_frames == [frame]
    (m1, m2) = report.measurements
    assert (m1.systolic, m1.diastolic, m1.pulse) == (120, 80, 70)
    assert m1.measured_at == datetime(2026, 3, 15, 9, 30)
    assert m1.raw == rec1
    assert m1.flag == 0
    assert m2.measured_at == datetime(2025, 12, 31, 23, 59)
    assert m2.layout is RecordLayout.A6


def test_parse_a6_frame_preserves_flag_bit() -> None:
    rec = a6_record(120, 80, 70, flag_bit=True)
    report = parse_a6_frame(a6_frame([rec]))
    assert report.measurements[0].flag == 0x80
    assert report.measurements[0].measured_at == DEFAULT_WHEN
    # a6 flag-bit semantics are still unconfirmed - decoded symbols stay None
    m = report.measurements[0]
    assert (m.mam, m.afib, m.ihb) == (None, None, None)


def test_parse_a6_frame_counts_invalid_records() -> None:
    report = parse_a6_frame(a6_frame([a6_record(), bytes(7), a6_record(80, 90, 70)]))
    assert len(report.measurements) == 1
    assert report.invalid_records == 2
    assert report.complete is True  # 1 + 2 >= 2


def test_parse_a6_frame_incomplete_download() -> None:
    report = parse_a6_frame(a6_frame([a6_record()], count=5))
    assert len(report.measurements) == 1
    assert report.reported_count == 5
    assert report.complete is False


def test_parse_a6_frame_rejects_short_answer() -> None:
    with pytest.raises(ProtocolError, match="short a6"):
        parse_a6_frame(response_frame(bytes(28)))


def test_parse_a6_frame_rejects_bad_checksum() -> None:
    frame = bytearray(a6_frame([a6_record()]))
    frame[-1] ^= 0xFF
    with pytest.raises(ProtocolError):
        parse_a6_frame(bytes(frame))


# --- bp3gy layout ---------------------------------------------------------------------


def test_parse_bp3gy_frame_round_trip() -> None:
    rec1 = bp3gy_record(120, 80, 70, datetime(2026, 3, 15, 9, 30), trailing=b"\xaa\xbb")
    rec2 = bp3gy_record(118, 76, 65, datetime(2024, 1, 2, 3, 4))
    report = parse_bp3gy_frame(bp3gy_frame([rec1, rec2]))
    assert report.layout is RecordLayout.BP3GY
    assert report.reported_count == 2  # history measurement number, frame index 7
    assert report.complete is True
    assert report.invalid_records == 0
    (m1, m2) = report.measurements
    assert (m1.systolic, m1.diastolic, m1.pulse) == (120, 80, 70)
    assert m1.measured_at == datetime(2026, 3, 15, 9, 30)
    assert m1.raw == rec1[:9]  # 8 data bytes + flag; the trailing pad byte is dropped
    assert m1.flag == 0xAA  # the 9th record byte, preserved verbatim
    # 0xAA = bit 7 cuffokr + bit 5 AFIB + bit 3 (MAM level 1) set
    assert (m1.mam, m1.afib, m1.ihb) == (True, True, False)
    assert m2.measured_at == datetime(2024, 1, 2, 3, 4)
    assert m2.flag == 0
    assert (m2.mam, m2.afib, m2.ihb) == (False, False, False)
    assert m1.user_slot == 2  # decoded from the preamble slot byte
    assert m2.user_slot == 2


def test_parse_bp3gy_frame_decodes_history_number() -> None:
    report = parse_bp3gy_frame(bp3gy_frame([bp3gy_record()], count=200))
    assert report.reported_count == 200
    assert report.complete is False  # device claims 200 records, only 1 decoded


def test_parse_bp3gy_frame_count_ignores_other_preamble_bytes() -> None:
    # The count is the history measurement number at frame index 7, even when
    # the mode / "current" count bytes are nonzero (a 4-byte read would be off).
    payload = bytes([0x00, 0x3A, 0x01, 0x09, 0x02, 0x00]) + bytes(32)
    frame = response_frame(payload + bp3gy_record())
    report = parse_bp3gy_frame(frame)
    assert report.reported_count == 9
    assert len(report.measurements) == 1


def test_parse_bp3gy_frame_ignores_implausible_slot() -> None:
    report = parse_bp3gy_frame(bp3gy_frame([bp3gy_record()], slot=0))
    assert report.measurements[0].user_slot is None


def test_parse_bp3gy_frame_decodes_memory_recall_symbols() -> None:
    # Flag bytes from the live capture, matched against the symbols the monitor
    # showed next to each reading in memory recall (December 2026) and confirmed
    # against Microlife's SDK: bit 7 cuffokr, bit 6 IHB, bit 5 AFIB, bits 4-3
    # the MAM level (any nonzero level = MAM reading).
    cases = [
        (0x80, False, False, False),  # cuffokr only - no symbols
        (0xC0, False, False, True),  # IHB only
        (0x98, True, False, False),  # MAM level 3
        (0xD8, True, False, True),  # MAM + IHB
        (0xF8, True, True, True),  # MAM + AFIB + IHB
        (0x88, True, False, False),  # MAM level 1 (bit 3 alone)
    ]
    for flag, mam, afib, ihb in cases:
        rec = bp3gy_record(trailing=bytes([flag, 0]))
        (m,) = parse_bp3gy_frame(bp3gy_frame([rec])).measurements
        assert (m.flag, m.mam, m.afib, m.ihb) == (flag, mam, afib, ihb)


def test_parse_bp3gy_frame_counts_invalid_records() -> None:
    dia_too_high = bp3gy_record(80, 90, 70)  # diastolic >= systolic
    report = parse_bp3gy_frame(bp3gy_frame([dia_too_high, bp3gy_record(), bytes(10)]))
    assert len(report.measurements) == 1
    assert report.invalid_records == 2


# --- layout detection and parsing ------------------------------------------------------


def test_detect_layout_both_shapes() -> None:
    assert detect_layout(a6_frame([a6_record()])) is RecordLayout.A6
    assert detect_layout(bp3gy_frame([bp3gy_record()])) is RecordLayout.BP3GY


def test_detect_layout_accepts_short_page_with_total_count() -> None:
    # A paged download may carry fewer records than the declared total.
    page = a6_frame([a6_record(120, 80, 70)], count=2)
    assert detect_layout(page) is RecordLayout.A6
    report = parse_measurements(page)
    assert report.reported_count == 2
    assert len(report.measurements) == 1
    assert not report.complete  # only one of two reported records decoded


def test_detect_layout_rejects_unknown_shape() -> None:
    with pytest.raises(ProtocolError, match="unrecognised"):
        detect_layout(response_frame(bytes(10)))


def test_parse_measurements_auto_detects_both_layouts() -> None:
    a6 = parse_measurements(a6_frame([a6_record(121, 81, 71)]))
    assert a6.layout is RecordLayout.A6
    assert a6.measurements[0].systolic == 121
    bp = parse_measurements(bp3gy_frame([bp3gy_record(122, 82, 72)]))
    assert bp.layout is RecordLayout.BP3GY
    assert bp.measurements[0].systolic == 122


def test_parse_measurements_forced_layout() -> None:
    frame = bp3gy_frame([bp3gy_record(123, 83, 73)])
    report = parse_measurements(frame, RecordLayout.BP3GY)
    assert report.layout is RecordLayout.BP3GY
    assert report.measurements[0].systolic == 123


def test_parse_measurements_falls_back_when_detected_layout_yields_nothing() -> None:
    # An a6-shaped frame (4 records, count field = 4) whose a6 records are all
    # invalid, but whose bytes also form exactly one valid bp3gy record.
    frame = bytearray(a6_frame([bytes(7) for _ in range(4)]))
    frame[42:50] = bp3gy_record(120, 80, 70, datetime(2026, 3, 15, 9, 30))[:8]
    frame[-1] = checksum(bytes(frame[:-1]))
    report = parse_measurements(bytes(frame))
    assert report.layout is RecordLayout.BP3GY
    assert len(report.measurements) == 1
    assert report.measurements[0].systolic == 120


def test_parse_measurements_rejects_garbage() -> None:
    with pytest.raises(ProtocolError):
        parse_measurements(response_frame(bytes(10)))


# --- paging / merge ---------------------------------------------------------------------


def test_merge_reports_concatenates_pages() -> None:
    page1 = parse_a6_frame(a6_frame([a6_record(120, 80, 70)], count=2))
    page2 = parse_a6_frame(a6_frame([a6_record(121, 81, 71)], count=2))
    merged = merge_reports([page1, page2])
    assert len(merged.measurements) == 2
    assert merged.reported_count == 2
    assert merged.complete is True
    assert merged.raw_frames == page1.raw_frames + page2.raw_frames
    assert merged.layout is RecordLayout.A6


def test_merge_reports_takes_first_known_count() -> None:
    bp = MeasurementsReport(  # a layout without a usable count field
        layout=RecordLayout.BP3GY,
        reported_count=None,
        measurements=[],
        invalid_records=0,
        raw_frames=[],
    )
    a6 = parse_a6_frame(a6_frame([a6_record()], count=7))
    merged = merge_reports([bp, a6])
    assert merged.reported_count == 7
    assert merged.invalid_records == 0


def test_merge_reports_rejects_empty() -> None:
    with pytest.raises(ProtocolError):
        merge_reports([])


# --- user ids ------------------------------------------------------------------------------


def test_parse_user_ids_full_frame() -> None:
    ids = parse_user_ids(user_id_frame(1, b"Anna", b"Bob"))
    assert ids.selected_slot == 1
    assert ids.names == {1: "Anna", 2: "Bob"}


def test_parse_user_ids_slot_two() -> None:
    ids = parse_user_ids(user_id_frame(2, b"Ann", b"Bobby"))
    assert ids.selected_slot == 2
    assert ids.names[2] == "Bobby"


def test_parse_user_ids_unknown_slot_is_none() -> None:
    ids = parse_user_ids(user_id_frame(3))
    assert ids.selected_slot is None


def test_parse_user_ids_empty_names() -> None:
    ids = parse_user_ids(user_id_frame(1, b"", b""))
    assert ids.names == {}
    assert ids.selected_slot == 1


def test_parse_user_ids_strips_non_printable() -> None:
    ids = parse_user_ids(user_id_frame(1, b"A\tna", b"B\x00b"))
    assert ids.names == {1: "Ana", 2: "Bb"}


def test_parse_user_ids_trims_zero_padding() -> None:
    # A live B6 Connect pads the 20-byte name fields with ASCII zeros and
    # stores device tokens when no human name was entered (captured 2026-12-23).
    frame = user_id_frame(
        1, name1=b"342916798CQ000000000", name2=b"010490247HU000000000", age1=26, age2=88
    )
    ids = parse_user_ids(frame)
    assert ids.names == {1: "342916798CQ", 2: "010490247HU"}
    assert ids.ages == {1: 26, 2: 88}


def test_parse_user_ids_fully_zero_names_are_unset() -> None:
    ids = parse_user_ids(user_id_frame(1, b"0" * 20, b"0" * 20))
    assert ids.names == {}


def test_parse_user_ids_ages() -> None:
    ids = parse_user_ids(user_id_frame(1, b"Anna", b"Bob", age1=67, age2=45))
    assert ids.ages == {1: 67, 2: 45}
    assert ids.names == {1: "Anna", 2: "Bob"}


def test_parse_user_ids_unset_and_implausible_ages_are_skipped() -> None:
    # 0 means "unset" on the device; absurd values are noise.
    ids = parse_user_ids(user_id_frame(1, b"Anna", b"Bob", age1=0, age2=255))
    assert ids.ages == {}


def test_parse_user_ids_keeps_the_raw_frame() -> None:
    frame = user_id_frame(2, b"Eva", b"Adam", age1=33, age2=44)
    ids = parse_user_ids(frame)
    assert ids.frame == frame
    assert ids.selected_slot == 2


def test_parse_user_ids_rejects_bad_checksum() -> None:
    frame = bytearray(user_id_frame())
    frame[-1] ^= 0xFF
    with pytest.raises(ProtocolError):
        parse_user_ids(bytes(frame))


def test_parse_user_ids_minimal_frame() -> None:
    # Only the command echo and slot byte; names and ages simply absent.
    ids = parse_user_ids(response_frame(bytes([0x05, 0x02])))
    assert ids.selected_slot == 2
    assert ids.names == {}
    assert ids.ages == {}


# --- dataclasses ------------------------------------------------------------------------------


def test_measurement_is_frozen() -> None:
    measurement = Measurement(120, 80, 70, DEFAULT_WHEN, b"\x01", RecordLayout.A6)
    with pytest.raises(FrozenInstanceError):
        measurement.systolic = 111  # type: ignore[misc]


def test_report_complete_without_count() -> None:
    from helpers import make_report

    assert make_report([], reported=None).complete is True
    assert make_report([], reported=1, invalid=0).complete is False
    assert make_report([], reported=1, invalid=1).complete is True
