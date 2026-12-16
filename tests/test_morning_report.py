"""morning_report.py — scheduling and uptime helpers."""

import morning_report as mr


def test_seconds_until_next_is_positive():
    assert mr.seconds_until_next_morning_report() >= 1.0


def test_mark_process_start_idempotent():
    mr._PROCESS_START_MONO = None
    mr._PROCESS_START_WALL_UTC = None
    mr.mark_process_start()
    a = mr._PROCESS_START_MONO
    mr.mark_process_start()
    assert mr._PROCESS_START_MONO == a
    assert mr._PROCESS_START_WALL_UTC is not None


def test_uptime_str_after_start():
    mr._PROCESS_START_MONO = None
    mr.mark_process_start()
    s = mr._uptime_str()
    assert "m" in s or "s" in s
