"""
test_time_horizon_priority.py — Tests for Time-Horizon Priority (15m > 1h > 1d > 1w).

Covers:
- Tier bucketing: Tier 0 (KXUPDOWN), Tier 1 (KXBTCD/KXETHD), Tier 2 (closing in 24h), Tier 3 (rest)
- Freshness: Tier 0 excludes markets with < 2 minutes until close
- _seconds_until_close, _get_tier, _build_tiered_candidates, _save_speed_priority_to_disk

Run: python test_time_horizon_priority.py
      or: pytest test_time_horizon_priority.py -v
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))

from kalshi_api import Market


def _make_bot():
    """Create a KalshiBot instance with __init__ bypassed for unit tests."""
    from bot import KalshiBot
    with patch.object(KalshiBot, '__init__', lambda s: None):
        bot = KalshiBot.__new__(KalshiBot)
    return bot


class TestSecondsUntilClose(unittest.TestCase):
    """Test _seconds_until_close with various close_time values."""

    def test_returns_none_when_no_close_time(self):
        bot = _make_bot()
        m = Market(ticker="X", title="No close", status="open", yes_bid=50, yes_ask=52, close_time="")
        self.assertIsNone(bot._seconds_until_close(m))

    def test_returns_positive_seconds_when_future(self):
        bot = _make_bot()
        later = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        m = Market(ticker="X", title="Later", status="open", yes_bid=50, yes_ask=52, close_time=later)
        secs = bot._seconds_until_close(m)
        self.assertIsNotNone(secs)
        self.assertGreater(secs, 9 * 60)
        self.assertLess(secs, 11 * 60)

    def test_returns_negative_seconds_when_past(self):
        bot = _make_bot()
        earlier = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        m = Market(ticker="X", title="Past", status="open", yes_bid=50, yes_ask=52, close_time=earlier)
        secs = bot._seconds_until_close(m)
        self.assertIsNotNone(secs)
        self.assertLess(secs, 0)


class TestGetTier(unittest.TestCase):
    """Test _get_tier: 0=HFT 15m, 1=Hourly, 2=Daily (24h), 3=Weekly."""

    def setUp(self):
        self.bot = _make_bot()

    def _market(self, ticker: str, close_seconds_from_now: float):
        ct = (datetime.now(timezone.utc) + timedelta(seconds=close_seconds_from_now)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        return Market(ticker=ticker, title=ticker, status="open", yes_bid=50, yes_ask=52, close_time=ct)

    def test_tier0_kxupdown(self):
        m = self._market("KXUPDOWN-BTC-15M", 600)
        self.assertEqual(self.bot._get_tier(m), 0)

    def test_tier1_kxbtcd(self):
        m = self._market("KXBTCD-27MAR-75000", 3600)
        self.assertEqual(self.bot._get_tier(m), 1)

    def test_tier1_kxethd(self):
        m = self._market("KXETHD-27MAR-4000", 7200)
        self.assertEqual(self.bot._get_tier(m), 1)

    def test_tier2_closing_within_24h(self):
        m = self._market("SOME-TICKER", 12 * 3600)  # 12 hours
        self.assertEqual(self.bot._get_tier(m), 2)

    def test_tier2_closing_just_under_24h(self):
        m = self._market("OTHER", 23 * 3600 + 59 * 60)
        self.assertEqual(self.bot._get_tier(m), 2)

    def test_tier3_closing_beyond_48h(self):
        # Tier 2 = closing within 48h; Tier 3 = beyond 48h
        m = self._market("WEEKLY-MARKET", 49 * 3600)
        self.assertEqual(self.bot._get_tier(m), 3)

    def test_tier3_no_close_time(self):
        m = Market(ticker="NO-CLOSE", title="x", status="open", yes_bid=50, yes_ask=52, close_time="")
        self.assertEqual(self.bot._get_tier(m), 3)


class TestBuildTieredCandidates(unittest.TestCase):
    """Test _build_tiered_candidates: bucketing and Tier 0 freshness (< 2 min excluded)."""

    def setUp(self):
        self.bot = _make_bot()

    def _market(self, ticker: str, close_seconds_from_now: float):
        ct = (datetime.now(timezone.utc) + timedelta(seconds=close_seconds_from_now)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        return Market(ticker=ticker, title=ticker, status="open", yes_bid=50, yes_ask=52, close_time=ct)

    def test_buckets_all_four_tiers(self):
        # Tier 0: 15m with enough time (> 2 min)
        m0 = self._market("KXUPDOWN-BTC-15M", 300)
        # Tier 1: hourly
        m1 = self._market("KXBTCD-27MAR-75K", 3600)
        # Tier 2: closing within 48h (e.g. 12h)
        m2 = self._market("DAILY-MKT", 12 * 3600)
        # Tier 3: closing beyond 48h (e.g. 3 days)
        m3 = self._market("WEEKLY-MKT", 3 * 86400)
        filtered = [m0, m1, m2, m3]
        tiered = self.bot._build_tiered_candidates(filtered)
        self.assertEqual(len(tiered[0]), 1)
        self.assertEqual(tiered[0][0].ticker, "KXUPDOWN-BTC-15M")
        self.assertEqual(len(tiered[1]), 1)
        self.assertEqual(tiered[1][0].ticker, "KXBTCD-27MAR-75K")
        self.assertEqual(len(tiered[2]), 1)
        self.assertEqual(tiered[2][0].ticker, "DAILY-MKT")
        self.assertEqual(len(tiered[3]), 1)
        self.assertEqual(tiered[3][0].ticker, "WEEKLY-MKT")

    def test_tier0_freshness_skips_under_2_minutes(self):
        m_stale = self._market("KXUPDOWN-ETH-15M", 90)   # 1.5 min left
        m_fresh = self._market("KXUPDOWN-BTC-15M", 180)  # 3 min left
        tiered = self.bot._build_tiered_candidates([m_stale, m_fresh])
        self.assertEqual(len(tiered[0]), 1)
        self.assertEqual(tiered[0][0].ticker, "KXUPDOWN-BTC-15M")

    def test_tier0_freshness_at_least_2_minutes_included(self):
        # Use 130s so after a short delay we're still >= 120s (boundary is inclusive)
        m = self._market("KXUPDOWN-X-15M", 130)
        tiered = self.bot._build_tiered_candidates([m])
        self.assertEqual(len(tiered[0]), 1)

    def test_tier0_freshness_just_under_2_minutes_excluded(self):
        m = self._market("KXUPDOWN-Y-15M", 119)
        tiered = self.bot._build_tiered_candidates([m])
        self.assertEqual(len(tiered[0]), 0)


class TestSaveSpeedPriorityToDisk(unittest.TestCase):
    """Test _save_speed_priority_to_disk creates/appends to file."""

    def test_writes_message_to_file(self):
        bot = _make_bot()
        with tempfile.TemporaryDirectory() as tmp:
            with patch('bot.os.path.dirname', return_value=tmp):
                with patch('bot.os.path.abspath', return_value=os.path.join(tmp, 'bot.py')):
                    bot._save_speed_priority_to_disk("🚀 SPEED PRIORITY: 15m/1h candidates moved to head of queue.")
            log_path = os.path.join(tmp, "speed_priority.log")
            self.assertTrue(os.path.exists(log_path))
            with open(log_path, encoding="utf-8") as f:
                content = f.read()
            self.assertIn("SPEED PRIORITY", content)
            self.assertIn("15m/1h", content)

    def test_appends_second_message(self):
        bot = _make_bot()
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "speed_priority.log")
            with open(log_path, "w", encoding="utf-8") as f:
                f.write("first line\n")
            with patch('bot.os.path.dirname', return_value=tmp):
                with patch('bot.os.path.abspath', return_value=os.path.join(tmp, 'bot.py')):
                    bot._save_speed_priority_to_disk("Second message")
            with open(log_path, encoding="utf-8") as f:
                lines = f.read().strip().split("\n")
            self.assertGreaterEqual(len(lines), 2)
            self.assertIn("Second message", lines[-1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
