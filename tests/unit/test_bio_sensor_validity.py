"""Unit tests for the shared bio-scan validity rule."""
from __future__ import annotations

from services.bio_sensor_mqtt import is_valid_scan


VALID_STATUS = 4


def test_valid_record_is_accepted():
    record = {"status": 4, "bpm": 72, "rpm": 16}
    assert is_valid_scan(record, VALID_STATUS) is True


def test_wrong_status_is_rejected():
    record = {"status": 0, "bpm": 72, "rpm": 16}
    assert is_valid_scan(record, VALID_STATUS) is False


def test_zero_bpm_is_rejected():
    record = {"status": 4, "bpm": 0, "rpm": 16}
    assert is_valid_scan(record, VALID_STATUS) is False


def test_zero_rpm_is_rejected():
    record = {"status": 4, "bpm": 72, "rpm": 0}
    assert is_valid_scan(record, VALID_STATUS) is False


def test_missing_bpm_is_rejected():
    record = {"status": 4, "rpm": 16}
    assert is_valid_scan(record, VALID_STATUS) is False


def test_missing_rpm_is_rejected():
    record = {"status": 4, "bpm": 72}
    assert is_valid_scan(record, VALID_STATUS) is False


def test_none_bpm_is_rejected():
    record = {"status": 4, "bpm": None, "rpm": 16}
    assert is_valid_scan(record, VALID_STATUS) is False


def test_custom_valid_status():
    record = {"status": 7, "bpm": 72, "rpm": 16}
    assert is_valid_scan(record, valid_status=7) is True
    assert is_valid_scan(record, valid_status=4) is False


# --- a-HR freshness (user ruling 2026-12-11, CORNER-094) -------------------
# Wisleep a-HR == bpm on a freshly computed frame; a-HR == 0 means bpm/rpm are
# carried over from the previous computation (after a move: the previous bed).

def test_fresh_reading_with_ahr_is_accepted():
    record = {"status": 4, "bpm": 113, "rpm": 14, "a-HR": 113, "a-RR": 14}
    assert is_valid_scan(record, VALID_STATUS) is True


def test_carried_over_reading_ahr_zero_is_rejected():
    # Field case 2026-12-10: 112/14 left over from the previous bed (113/14).
    record = {"status": 4, "bpm": 112, "rpm": 14, "a-HR": 0, "a-RR": 0}
    assert is_valid_scan(record, VALID_STATUS) is False


def test_ahr_zero_rejected_even_when_arr_fresh():
    record = {"status": 4, "bpm": 80, "rpm": 19, "a-HR": 0, "a-RR": 19}
    assert is_valid_scan(record, VALID_STATUS) is False


def test_ahr_none_or_garbage_is_rejected():
    for v in (None, "", "x"):
        record = {"status": 4, "bpm": 72, "rpm": 16, "a-HR": v}
        assert is_valid_scan(record, VALID_STATUS) is False


def test_record_without_ahr_key_keeps_old_rule():
    # Synthetic demo records and other feeds do not send a-HR.
    record = {"status": 4, "bpm": 72, "rpm": 16}
    assert is_valid_scan(record, VALID_STATUS) is True


def test_scan_details_wording():
    from services.bio_sensor_mqtt import (
        SCAN_DETAILS_INVALID, SCAN_DETAILS_STALE, SCAN_DETAILS_VALID, scan_details,
    )
    assert scan_details({"status": 4, "bpm": 72, "rpm": 16, "a-HR": 72}, 4) == SCAN_DETAILS_VALID
    assert scan_details({"status": 4, "bpm": 112, "rpm": 14, "a-HR": 0}, 4) == SCAN_DETAILS_STALE
    assert scan_details({"status": 2, "bpm": 112, "rpm": 14, "a-HR": 0}, 4) == SCAN_DETAILS_INVALID
    assert scan_details({"status": 4, "bpm": 0, "rpm": 0, "a-HR": 0}, 4) == SCAN_DETAILS_INVALID
