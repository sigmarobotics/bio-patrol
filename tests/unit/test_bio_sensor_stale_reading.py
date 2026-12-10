"""CORNER-094 / user ruling 2026-12-11: a status-4 frame whose a-HR is 0 carries
the previous computation's bpm/rpm (after a move: the previous bed's reading)
and must not be filed as this bed's valid scan.

Field case 2026-12-10: a bed was saved as 112/14 (a-HR=0) right after the
previous bed measured 113/14 (a-HR=113).
"""
import asyncio

from services.bio_sensor_mqtt import SCAN_DETAILS_STALE
from tests.unit.test_bio_sensor_all_frames import _script_frames
from tests.unit.test_bio_sensor_message_dedup import _three_round_client

STALE = {"records": [{"status": 4, "bpm": 112, "rpm": 14, "a-HR": 0, "a-RR": 0}]}
FRESH = {"records": [{"status": 4, "bpm": 68, "rpm": 15, "a-HR": 68, "a-RR": 15}]}


def test_stale_frame_skipped_until_fresh_one_arrives(tmp_path, monkeypatch):
    client = _three_round_client(tmp_path, monkeypatch)
    _script_frames(monkeypatch, client, [[STALE], [STALE, FRESH]])

    outcome = asyncio.run(client.get_valid_scan_data(target_bed="B_2", bed_name="2"))

    assert outcome.valid_record["bpm"] == 68
    assert outcome.valid_record["rpm"] == 15
    assert outcome.retry_count == 1


def test_only_stale_frames_end_without_valid_reading(tmp_path, monkeypatch):
    client = _three_round_client(tmp_path, monkeypatch)
    _script_frames(monkeypatch, client, [[STALE], [STALE], [STALE]])

    outcome = asyncio.run(client.get_valid_scan_data(target_bed="B_2", bed_name="2"))

    assert outcome.valid_record is None
    assert outcome.last_failure_reason == SCAN_DETAILS_STALE
    assert outcome.last_record_raw["bpm"] == 112  # kept for the record, not as valid


def test_stale_row_keeps_vitals_out_of_columns(tmp_path, monkeypatch):
    import json
    import sqlite3

    client = _three_round_client(tmp_path, monkeypatch)
    _script_frames(monkeypatch, client, [[STALE], [STALE], [STALE]])

    asyncio.run(client.get_valid_scan_data(target_bed="B_2", bed_name="2"))

    conn = sqlite3.connect(client.db_path)
    rows = conn.execute(
        "SELECT status, bpm, rpm, is_valid, details, data_json FROM sensor_scan_data"
    ).fetchall()
    conn.close()
    assert rows
    for status, bpm, rpm, is_valid, details, data_json in rows:
        assert (status, bpm, rpm, is_valid, details) == (4, None, None, 0, SCAN_DETAILS_STALE)
        assert json.loads(data_json)["bpm"] == 112  # raw frame kept for audit
