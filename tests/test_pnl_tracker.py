"""pnl_tracker.py — pure helpers and CSV append (no Kalshi I/O)."""

from datetime import date

import pytest

import pnl_tracker


def test_compute_roi_pct():
    assert pnl_tracker.compute_roi_pct(10000.0, 10150.0) == pytest.approx(1.5, rel=1e-9)
    assert pnl_tracker.compute_roi_pct(10000.0, 9850.0) == pytest.approx(-1.5, rel=1e-9)
    assert pnl_tracker.compute_roi_pct(0.0, 100.0) == 0.0


def test_monday_of():
    # 2026-03-25 is Wednesday
    d = date(2026, 3, 25)
    assert pnl_tracker.monday_of(d) == date(2026, 3, 23)


def test_last_day_of_calendar_month():
    assert pnl_tracker.last_day_of_calendar_month("2026-02") == date(2026, 2, 28)
    assert pnl_tracker.last_day_of_calendar_month("2024-02") == date(2024, 2, 29)
    assert pnl_tracker.last_day_of_calendar_month("2026-12") == date(2026, 12, 31)


def test_append_track_book_writes_header(tmp_path, monkeypatch):
    csv_path = tmp_path / "pnl_track_book.csv"
    monkeypatch.setattr(pnl_tracker, "PNL_TRACK_BOOK_PATH", csv_path)
    pnl_tracker.append_track_book_row(
        row_date="2026-03-25",
        timeframe="Daily",
        starting_balance=10000.0,
        ending_balance=10050.0,
        net_profit=50.0,
        roi_pct=0.5,
    )
    text = csv_path.read_text(encoding="utf-8")
    assert "Date" in text and "Timeframe" in text
    assert "Daily" in text and "10000.00" in text
