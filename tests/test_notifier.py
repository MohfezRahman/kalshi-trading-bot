"""notifier.py — empty webhook is a no-op; fill helpers are deterministic."""

import pytest

from kalshi_api import OrderResult
from notifier import _kalshi_fill_summary, _poly_fill_summary


def test_kalshi_fill_summary_yes():
    kr = OrderResult(
        order_id="o1",
        status="executed",
        filled_count=2,
        remaining_count=0,
        yes_price=55,
        raw={},
    )
    s = _kalshi_fill_summary(kr, "yes", 2, 55)
    assert "YES @ 55¢" in s
    assert "filled 2/2" in s


def test_poly_fill_summary_avg_price():
    d = {"avgPrice": "0.42", "status": "matched"}
    assert "avgPrice=0.42" in _poly_fill_summary(d)


def test_poly_fill_summary_nested_order():
    d = {"order": {"price": 0.51}}
    assert "price=0.51" in _poly_fill_summary(d)


@pytest.mark.asyncio
async def test_notify_trade_fill_skips_without_webhook(monkeypatch):
    import notifier

    monkeypatch.setattr(notifier.config, "DISCORD_WEBHOOK_URL", "")
    await notifier.notify_trade_fill_discord(
        action="buy",
        side="yes",
        ticker="KX-X",
        size=1,
        price_cents=50,
        total_value_usd=0.50,
        is_paper=True,
    )


@pytest.mark.asyncio
async def test_notify_trade_closed_skips_without_webhook(monkeypatch):
    import notifier

    monkeypatch.setattr(notifier.config, "DISCORD_WEBHOOK_URL", "")
    await notifier.notify_trade_closed_discord(
        ticker="KX-X",
        side="yes",
        contracts=1,
        net_profit_usd=1.0,
        roi_pct=10.0,
        cost_basis_usd=10.0,
        is_paper=False,
    )


@pytest.mark.asyncio
async def test_notify_arbitrage_skips_without_webhook(monkeypatch):
    import notifier

    monkeypatch.setattr(notifier.config, "DISCORD_WEBHOOK_URL", "")
    # Must return immediately without HTTP
    await notifier.notify_arbitrage_live_discord(
        kalshi_ticker="KX-TEST",
        poly_slug="test-market",
        leg_usd=2.0,
        duration_seconds=0.1,
        completed_at_utc=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
        kalshi_side="yes",
        limit_price_cents=50,
        n_contracts=1,
        k_ok=False,
        k_res=RuntimeError("x"),
        p_ok=False,
        p_res=RuntimeError("y"),
    )
