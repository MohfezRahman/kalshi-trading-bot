import pytest


from kalshi_api import Market, OrderBook


@pytest.mark.asyncio
async def test_router_skips_without_brain_when_below_threshold(monkeypatch):
    monkeypatch.setenv("SCOUT_BRAIN_ROUTING_ENABLED", "true")
    monkeypatch.setenv("SCOUT_THRESHOLD", "0.80")

    import model_router as mr

    async def _fake_scout(_market):
        # prob_yes=0.70, implied_yes=0.55 => side=yes, conviction=0.70 < 0.80 → should skip brain
        return (0.15, 0.70)

    monkeypatch.setattr(mr, "gemini_sniper_scan_mathematical_edge", _fake_scout)

    router = mr.ModelRouter(fallback_consensus_engine=None)

    # Market: yes_bid/yes_ask in cents; yes_ask=55 => implied_yes=0.55
    m = Market(
        ticker="TEST",
        title="Mock market",
        status="open",
        yes_bid=45,
        yes_ask=55,
        volume=100,
        open_interest=50,
        close_time="2026-12-31T23:59:59Z",
        category="test",
        subtitle="",
    )

    # Force brain to explode if called (ensures it wasn't called).
    async def _brain_fail(*args, **kwargs):
        raise AssertionError("Brain should not be called when scout conviction < threshold")

    monkeypatch.setattr(router, "_brain_prob_yes", _brain_fail)

    res = await router.evaluate(m, OrderBook(ticker="TEST"))
    assert res.action == "skip"
    assert res.decision_tag == "[ROUTER SCOUT SKIP]"
    assert res.gemini_score == pytest.approx(0.70)


@pytest.mark.asyncio
async def test_router_calls_brain_when_above_threshold(monkeypatch):
    monkeypatch.setenv("SCOUT_BRAIN_ROUTING_ENABLED", "true")
    monkeypatch.setenv("SCOUT_THRESHOLD", "0.60")

    import model_router as mr

    async def _fake_scout(_market):
        # prob_yes=0.70, implied_yes=0.55 => side=yes, conviction=0.70 >= 0.60 → should call brain
        return (0.15, 0.70)

    monkeypatch.setattr(mr, "gemini_sniper_scan_mathematical_edge", _fake_scout)

    router = mr.ModelRouter(fallback_consensus_engine=None)

    async def _fake_brain_prob_yes(_market, _orderbook, *, scout):
        # Return prob_yes=0.90 and check that we received the scout.
        assert scout.prob_yes == pytest.approx(0.70)
        return 0.90, {"brain_prob_yes": 0.90}, {"brain": "ok"}, "GEMINI_BRAIN_ROUTER"

    monkeypatch.setattr(router, "_brain_prob_yes", _fake_brain_prob_yes)

    m = Market(
        ticker="TEST",
        title="Mock market",
        status="open",
        yes_bid=45,
        yes_ask=55,
        volume=100,
        open_interest=50,
        close_time="2026-12-31T23:59:59Z",
        category="test",
        subtitle="",
    )

    res = await router.evaluate(m, OrderBook(ticker="TEST"))
    assert res.action in ("buy_yes", "skip")
    assert res.decision_tag == "[ROUTER BRAIN]"
    assert res.gemini_score == pytest.approx(0.90)

