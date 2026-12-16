"""
Test _is_stale_resolution_date: only trade present and future, not past.
"""
import re
import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

# Run from project root so bot can be imported
sys.path.insert(0, ".")


def _is_stale_resolution_date_standalone(title: str, today: datetime) -> bool:
    """Copy of bot's logic for testing without instantiating KalshiBot (no API)."""
    if not title or not isinstance(title, str):
        return False
    months = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
              "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
              "march": 3, "january": 1, "february": 2, "april": 4, "june": 6,
              "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12}
    month_pat = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    day_pat = r"(\d{1,2})(?:st|nd|rd|th)?"
    patterns = [
        rf"\bfor\s+{month_pat}\s*\.?\s*{day_pat}\b",
        rf"\bon\s+{month_pat}\s*\.?\s*{day_pat}\b",
        rf"\bas\s+of\s+{month_pat}\s*\.?\s*{day_pat}\b",
        rf"\b{month_pat}\s*\.?\s*{day_pat}\s+(?:reading|close|settlement)\b",
        rf"\bby\s+{month_pat}\s*\.?\s*{day_pat}\b",
    ]
    text = title.lower()
    match = None
    for pat in patterns:
        match = re.search(pat, text)
        if match:
            break
    if not match:
        return False
    try:
        month_str = match.group(1)
        month = months.get(month_str[:3]) or months.get(month_str)
        if month is None:
            return False
        day = int(match.group(2))
        if day < 1 or day > 31:
            return False
        now = today
        ref = now.replace(month=month, day=day, hour=0, minute=0, second=0, microsecond=0)
        return ref.date() < now.date()
    except (ValueError, KeyError, TypeError):
        return False


def test_stale_resolution_date():
    """Test that past-dated titles are stale, present/future are not."""
    today = datetime(2026, 3, 14, 12, 0, 0, tzinfo=timezone.utc)
    check = lambda t: _is_stale_resolution_date_standalone(t, today)

    # --- Past (should be stale = True) ---
    assert check("Will Trump approval be above 42% for Mar 1") is True, "for Mar 1 is past"
    assert check("Approval rating for Mar 1") is True, "for Mar 1"
    assert check("On Jan 15 the index closed") is True, "on Jan 15 is past"
    assert check("As of Feb 28 reading") is True, "as of Feb 28 is past"
    assert check("Mar 1 reading") is True, "Mar 1 reading is past"
    assert check("Settlement by Mar 1") is True, "by Mar 1 is past"
    assert check("Will Donald Trump's approval rating be above 42.0% for Mar 1") is True, "Trump Mar 1"

    # --- Future or today (should be stale = False) ---
    assert check("Bitcoin price on Friday at 5pm EDT?") is False, "no date pattern"
    assert check("Will ETH be above 2500 for Mar 19?") is False, "for Mar 19 is future"
    assert check("Price on Mar 20 2026") is False, "Mar 20 is future"
    assert check("As of Apr 1") is False, "Apr 1 is future"
    assert check("Mar 14 reading") is False, "Mar 14 is today (not past)"
    assert check("By Dec 31") is False, "Dec 31 is future"
    assert check("Bitcoin price on Mar 20, 2026?") is False, "Mar 20 future"

    print("test_stale_resolution_date: all assertions passed.")


def test_filter_excludes_stale_market():
    """Test that _filter_markets excludes a market with past resolution date."""
    from bot import KalshiBot
    from kalshi_api import Market

    with patch("bot.KalshiClient", MagicMock()):
        bot = KalshiBot()
    stale_market = Market(
        ticker="KXVOTEHUBTRUMPUPDOWN-26MAR19",
        title="Will Donald Trump's approval rating be above 42.0% for Mar 1",
        subtitle="",
        status="open",
        yes_bid=50,
        yes_ask=52,
        close_time="2026-03-19T21:00:00Z",
        category="politics",
    )
    future_market = Market(
        ticker="KXBTCD-26MAR2017-T70000",
        title="Bitcoin price on Mar 20, 2026?",
        subtitle="",
        status="open",
        yes_bid=55,
        yes_ask=57,
        close_time="2026-03-20T21:00:00Z",
        category="crypto",
    )
    today = datetime(2026, 3, 14, 12, 0, 0, tzinfo=timezone.utc)
    with patch("bot.datetime") as m_dt:
        m_dt.now.return_value = today
        filtered = bot._filter_markets([stale_market, future_market], balance_cents=100_00)
    tickers = [m.ticker for m in filtered]
    assert "KXVOTEHUBTRUMPUPDOWN-26MAR19" not in tickers, "stale market should be filtered out"
    assert "KXBTCD-26MAR2017-T70000" in tickers, "future market should pass"
    print("test_filter_excludes_stale_market: stale excluded, future kept.")


if __name__ == "__main__":
    test_stale_resolution_date()
    test_filter_excludes_stale_market()
    print("All tests passed.")
