"""DailyBudgetMonitor: combined OpenRouter + Gemini cap."""

import json
import tempfile
from pathlib import Path

import pytest

from spend_tracker import DailyBudgetMonitor, _utc_today


def test_combined_cap_opensrouter_plus_gemini():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "spend.json"
        m = DailyBudgetMonitor(p, cap_usd=1.0)
        m.add_openrouter_usd(0.3)
        m.add_gemini_usd(0.4)
        assert m.spend_today_usd == pytest.approx(0.7)
        assert not m.is_budget_exceeded()
        m.add_gemini_usd(0.31)
        assert m.is_budget_exceeded()


def test_legacy_spend_usd_migration():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "spend.json"
        p.write_text(
            json.dumps({"date_utc": _utc_today(), "spend_usd": 0.42}),
            encoding="utf-8",
        )
        m = DailyBudgetMonitor(p, cap_usd=10.0)
        assert m.spend_gemini_usd == pytest.approx(0.42)
        assert m.spend_openrouter_usd == pytest.approx(0.0)
