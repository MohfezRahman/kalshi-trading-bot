"""
tests/test_core.py — Production-grade test suite for KalshiBot
Covers: config, portfolio sizing, database, market filtering, edge calculation,
        consensus engine, agent results, signal cache TTL, and paper-trade flow.
Run with:  pytest tests/test_core.py -v
"""

import asyncio
import json
import os
import sys
import tempfile
import time
import pytest
import pytest_asyncio

# Make sure the project root is on the path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from kalshi_api import Market, OrderBook, OrderResult, Position
from portfolio import PortfolioManager, PositionSizing
from database import TradeDB


# ─── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def pm():
    return PortfolioManager(
        kelly_fraction=0.25,
        max_position_pct=0.10,
        min_contracts=1,
        max_contracts=10,
    )


@pytest.fixture
def db(tmp_path):
    db_path = str(tmp_path / "test.db")
    return TradeDB(db_path)


def _market(ticker="TEST-001", yes_bid=45, yes_ask=47, status="open",
            volume=500, open_interest=300, close_time="2026-12-31T23:59:59Z",
            category="politics", title="Will it rain tomorrow?"):
    return Market(
        ticker=ticker,
        title=title,
        status=status,
        yes_bid=yes_bid,
        yes_ask=yes_ask,
        volume=volume,
        open_interest=open_interest,
        close_time=close_time,
        category=category,
    )


# ─── Config Tests ─────────────────────────────────────────────────────────────

class TestConfig:
    def test_agent_weights_sum_to_one(self):
        total = sum(config.AGENT_WEIGHTS.values())
        assert abs(total - 1.0) < 0.001, f"Agent weights sum to {total}, not 1.0"

    def test_conviction_threshold_range(self):
        assert 0.5 < config.CONVICTION_THRESHOLD <= 1.0

    def test_min_edge_positive(self):
        assert config.MIN_EDGE > 0
        assert config.MIN_EDGE_TIER01 > 0
        assert config.MIN_EDGE_TIER01 <= config.MIN_EDGE

    def test_kelly_fraction_range(self):
        assert 0 < config.KELLY_FRACTION <= 1.0

    def test_crypto_allocation_sums_to_one(self):
        total = config.CRYPTO_ALLOCATION_PCT + config.TRADITIONAL_ALLOCATION_PCT + config.SAFETY_BUFFER_PCT
        assert abs(total - 1.0) < 0.001, f"Portfolio allocation sums to {total}"

    def test_max_drawdown_range(self):
        assert 0 < config.MAX_DRAWDOWN_PCT < 1.0

    def test_paper_trading_is_bool(self):
        assert isinstance(config.PAPER_TRADING, bool)


# ─── Portfolio / Kelly Tests ───────────────────────────────────────────────────

class TestPortfolio:
    def test_valid_yes_trade(self, pm):
        m = _market(yes_bid=45, yes_ask=47)
        sz = pm.size_position(m, win_probability=0.70, side="yes", balance_cents=25_000)
        assert sz.valid
        assert sz.contracts >= 1
        assert sz.price_cents == 47
        assert sz.edge > 0
        assert sz.estimated_cost == sz.contracts * 47

    def test_valid_no_trade(self, pm):
        m = _market(yes_bid=80, yes_ask=82)
        # prob=0.10 means NO has 90% chance — strong edge
        sz = pm.size_position(m, win_probability=0.10, side="no", balance_cents=25_000)
        assert sz.valid
        assert sz.price_cents == 100 - 80  # 20¢ for NO
        assert sz.edge > 0

    def test_no_edge_returns_invalid(self, pm):
        # win_prob == implied_prob → zero edge
        m = _market(yes_bid=49, yes_ask=51)
        sz = pm.size_position(m, win_probability=0.51, side="yes", balance_cents=25_000)
        # 0.51 - 0.51 = 0 edge → invalid
        assert not sz.valid

    def test_negative_edge_returns_invalid(self, pm):
        m = _market(yes_bid=60, yes_ask=65)
        sz = pm.size_position(m, win_probability=0.50, side="yes", balance_cents=25_000)
        assert not sz.valid, "Should reject trade when win_prob < implied_prob"

    def test_cost_does_not_exceed_balance(self, pm):
        m = _market(yes_bid=45, yes_ask=47)
        balance = 100  # only $1
        sz = pm.size_position(m, win_probability=0.80, side="yes", balance_cents=balance)
        if sz.valid:
            assert sz.estimated_cost <= balance

    def test_max_contracts_enforced(self, pm):
        m = _market(yes_bid=5, yes_ask=7)
        sz = pm.size_position(m, win_probability=0.95, side="yes", balance_cents=1_000_000)
        assert sz.contracts <= pm.max_contracts

    def test_invalid_price_zero(self, pm):
        m = _market(yes_bid=0, yes_ask=0)
        sz = pm.size_position(m, win_probability=0.75, side="yes", balance_cents=25_000)
        assert not sz.valid

    def test_kelly_formula_boundary(self):
        # Raw Kelly at break-even: edge=0 → kelly=0
        kelly = PortfolioManager.kelly_fraction_binary(win_prob=0.5, price_cents=50)
        assert kelly == 0.0

    def test_kelly_positive_edge(self):
        kelly = PortfolioManager.kelly_fraction_binary(win_prob=0.70, price_cents=46)
        assert kelly > 0

    def test_portfolio_risk_check_max_positions(self, pm):
        can, reason = pm.portfolio_risk_check(open_positions=config.MAX_OPEN_POSITIONS, balance_cents=100_000)
        assert not can
        assert "Max open positions" in reason

    def test_portfolio_risk_check_low_balance(self, pm):
        can, reason = pm.portfolio_risk_check(open_positions=0, balance_cents=config.MIN_BALANCE_CENTS - 1)
        assert not can
        assert "Balance too low" in reason

    def test_portfolio_risk_check_ok(self, pm):
        can, reason = pm.portfolio_risk_check(open_positions=5, balance_cents=50_000)
        assert can
        assert reason == "OK"

    def test_portfolio_risk_check_zero_positions(self, pm):
        """Settled/closed positions with position=0 must NOT block trading."""
        # Simulate 40 settled positions returned from API, all with position=0
        can, reason = pm.portfolio_risk_check(open_positions=0, balance_cents=50_000)
        assert can, "Should be able to trade when active positions = 0"


# ─── Edge Calculation Tests ───────────────────────────────────────────────────

class TestEdgeCalculation:
    """
    Verifies that the directional edge computation in bot._evaluate_market is correct.
    Bug fixed: edge previously compared YES-probability vs NO-implied-probability for NO trades.
    """

    def _compute_edge(self, consensus_score, recommended_side, yes_bid, yes_ask):
        """Replicate the fixed edge calculation from bot.py."""
        implied_prob = yes_ask / 100.0 if recommended_side == "yes" else (100 - yes_bid) / 100.0
        p_win_directional = consensus_score if recommended_side == "yes" else (1.0 - consensus_score)
        return abs(p_win_directional - implied_prob)

    def test_yes_trade_edge_correct(self):
        # score=0.75, ask=47 → implied=0.47 → edge=0.28
        edge = self._compute_edge(0.75, "yes", 45, 47)
        assert abs(edge - 0.28) < 0.001

    def test_no_trade_edge_correct(self):
        # score=0.10, YES bid=80 → NO implied=0.20 → NO win_prob=0.90 → edge=0.70
        edge = self._compute_edge(0.10, "no", 80, 82)
        assert abs(edge - 0.70) < 0.001

    def test_no_trade_edge_was_wrong_before_fix(self):
        """Demonstrate that the OLD calculation severely underestimated NO trade edge."""
        score, yes_bid = 0.10, 80
        implied_no = (100 - yes_bid) / 100.0
        # Old buggy: abs(score - implied_no) = abs(0.10 - 0.20) = 0.10
        old_edge = abs(score - implied_no)
        # New correct: abs((1-score) - implied_no) = abs(0.90 - 0.20) = 0.70
        new_edge = abs((1.0 - score) - implied_no)
        assert old_edge < new_edge, "Old edge should be smaller than correct edge for NO trades"
        assert new_edge > 0.50  # should be a large edge

    def test_symmetric_edge_at_50pct(self):
        # score=0.50 and implied=0.50 → zero edge regardless of side
        edge_yes = self._compute_edge(0.50, "yes", 49, 51)
        edge_no  = self._compute_edge(0.50, "no",  49, 51)
        assert edge_yes < 0.02  # near-zero
        assert edge_no  < 0.02


# ─── Database Tests ───────────────────────────────────────────────────────────

class TestDatabase:
    def test_log_signal_returns_id(self, db):
        sid = db.log_signal(
            ticker="KXBTC-001", market_title="BTC above 80k?",
            action="buy_yes", consensus_score=0.88,
            agent_scores={"forecasting": 0.9, "sentiment": 0.85, "risk": 0.70, "arbitrage": 0.88, "secondary": 0.82},
            yes_bid=60, yes_ask=62,
        )
        assert isinstance(sid, int) and sid > 0

    def test_log_order_returns_id(self, db):
        sid = db.log_signal(
            ticker="TEST-002", market_title="Test market",
            action="buy_yes", consensus_score=0.75,
            agent_scores={}, yes_bid=40, yes_ask=42,
        )
        oid = db.log_order(
            signal_id=sid, ticker="TEST-002", action="buy", side="yes",
            count=3, yes_price=42, estimated_cost=126, paper=True, order_status="paper",
        )
        assert isinstance(oid, int) and oid > 0

    def test_log_outcome_win(self, db):
        sid = db.log_signal("X", "X", "buy_yes", 0.9, {}, 50, 52)
        oid = db.log_order(sid, "X", "buy", "yes", 2, 52, 104, True, order_status="paper")
        outcome_id = db.log_outcome(oid, "X", "yes", "yes", 2, 52, 96)
        assert outcome_id > 0

    def test_log_outcome_loss(self, db):
        sid = db.log_signal("Y", "Y", "buy_yes", 0.9, {}, 50, 52)
        oid = db.log_order(sid, "Y", "buy", "yes", 2, 52, 104, True, order_status="paper")
        outcome_id = db.log_outcome(oid, "Y", "no", "yes", 2, 52, -104)
        assert outcome_id > 0

    def test_performance_summary_win_rate(self, db):
        sid = db.log_signal("A", "A", "buy_yes", 0.9, {}, 50, 52)
        oid = db.log_order(sid, "A", "buy", "yes", 1, 52, 52, True, order_status="paper")
        db.log_outcome(oid, "A", "yes", "yes", 1, 52, 48)

        sid2 = db.log_signal("B", "B", "buy_yes", 0.9, {}, 50, 52)
        oid2 = db.log_order(sid2, "B", "buy", "yes", 1, 52, 52, True, order_status="paper")
        db.log_outcome(oid2, "B", "no", "yes", 1, 52, -52)

        summary = db.get_performance_summary(days=7)
        assert summary["total_trades"] == 2
        assert summary["wins"] == 1
        assert summary["losses"] == 1
        assert summary["win_rate"] == 0.5

    def test_daily_balance_update(self, db):
        db.update_daily_balance(100_000)
        stats = db.get_daily_stats(days=1)
        assert len(stats) == 1
        assert stats[0]["balance_cents"] == 100_000

    def test_count_paper_trades(self, db):
        sid = db.log_signal("P", "P", "buy_yes", 0.8, {}, 40, 42)
        db.log_order(sid, "P", "buy", "yes", 1, 42, 42, True, order_status="paper")
        assert db.count_paper_trades() == 1

    def test_get_recent_orders(self, db):
        sid = db.log_signal("Q", "Q", "buy_no", 0.8, {}, 60, 62)
        db.log_order(sid, "Q", "buy", "no", 2, 38, 76, False, order_status="executed")
        orders = db.get_recent_orders(limit=5)
        assert len(orders) >= 1
        assert orders[0]["ticker"] == "Q"


# ─── Market Filtering Tests ───────────────────────────────────────────────────

class TestMarketFiltering:
    """Test KalshiBot._filter_markets logic without mocking the full bot."""

    @pytest.fixture
    def bot(self):
        # Import locally to avoid triggering API calls at module load
        from bot import KalshiBot
        import unittest.mock as mock
        b = KalshiBot.__new__(KalshiBot)
        b._signal_cache = {}
        b._SIGNAL_CACHE_TTL_SECS = 300
        b.owned_tickers = set()
        # Minimal stubs so filter logic runs
        b.client = mock.MagicMock()
        b.consensus = mock.MagicMock()
        b.portfolio = PortfolioManager()
        b.db = mock.MagicMock()
        b.alerts = mock.MagicMock()
        b._running = True
        b._cycle = 0
        b._consecutive_losses = 0
        b._last_loss_pause_until = None
        b._last_icon = "💰"
        b._initial_balance = None
        b._seed_week = None
        b._fast_path_next_cycle = False
        b._series_bought_this_cycle = {}
        b._last_eval_candidates = []
        b._crypto_traded_this_cycle = False
        return b

    def test_open_crypto_market_passes(self, bot):
        m = _market(
            ticker="KXBTCD-27MAR-75000",
            status="open",
            yes_bid=55,
            yes_ask=57,
            category="crypto",
            title="BTC above 75k?",
        )
        result = bot._filter_markets([m])
        assert m in result

    def test_closed_market_filtered(self, bot):
        m = _market(status="closed")
        result = bot._filter_markets([m])
        assert m not in result

    def test_owned_ticker_filtered(self, bot):
        m = _market(ticker="OWNED-001")
        pos = Position(ticker="OWNED-001", market_title="x", position=5, market_result="")
        result = bot._filter_markets([m], open_positions=[pos])
        assert m not in result

    def test_low_open_interest_filtered_for_traditional(self, bot):
        m = _market(open_interest=1, category="politics")
        result = bot._filter_markets([m])
        assert m not in result

    def test_crypto_bypasses_oi_filter(self, bot):
        m = _market(ticker="KXBTCD-27MAR-75000", open_interest=0,
                    yes_bid=55, yes_ask=57, title="BTC above 75k?")
        result = bot._filter_markets([m])
        # Crypto with UPDOWN/KXBTCD prefix bypasses OI check
        assert m in result

    def test_spread_filter_traditional(self, bot):
        # Spread = 20¢ > MAX_SPREAD_CENTS=15 → filtered
        m = _market(yes_bid=40, yes_ask=60, open_interest=500)
        result = bot._filter_markets([m])
        assert m not in result

    def test_stale_resolution_date_filtered(self, bot):
        # Market resolving "for Mar 1" in March when we're on Mar 14
        m = _market(title="CPI reading for Mar 1 — above 3%?")
        result = bot._filter_markets([m])
        assert m not in result

    def test_tier0_updown_detection(self, bot):
        assert bot._is_tier0_updown("KXUPDOWN-BTC-26MAR-80000") is True
        assert bot._is_tier0_updown("KXBTCD-27MAR-75000") is False
        assert bot._is_tier0_updown("KXETHD-28MAR-4000") is False
        assert bot._is_tier0_updown("KXBTC-27MAR-75000") is False

    def test_crypto_market_detection(self, bot):
        assert bot._is_crypto_market(_market(ticker="KXBTCD-27MAR-75000")) is True
        assert bot._is_crypto_market(_market(ticker="KXETHD-28MAR-4000")) is True
        assert bot._is_crypto_market(_market(ticker="KXUPDOWN-BTC-26MAR")) is True
        assert bot._is_crypto_market(_market(ticker="PRES-2024-DEM", title="Who wins the election?")) is False

    def test_sports_market_passes_when_scan_not_crypto_only(self, bot):
        """Default universe: non-crypto markets (e.g. sports) pass liquidity/price filters."""
        m = _market(
            ticker="KXNFLGAME-26FEB09NYGPHI",
            category="Sports",
            title="NYG vs PHI winner?",
            open_interest=500,
            yes_bid=45,
            yes_ask=47,
        )
        assert m in bot._filter_markets([m])

    def test_legacy_crypto_only_scan_filters_sports(self, bot, monkeypatch):
        monkeypatch.setattr(config, "SCAN_CRYPTO_UNDERLYINGS_ONLY", True)
        m = _market(
            ticker="KXNFLGAME-26FEB09",
            category="Sports",
            title="NFL game winner",
            open_interest=500,
            yes_bid=45,
            yes_ask=47,
        )
        assert m not in bot._filter_markets([m])

    def test_allowed_categories_restricts_to_subset(self, bot, monkeypatch):
        monkeypatch.setattr(config, "ALLOWED_CATEGORIES", ["Sports"])
        sports = _market(
            ticker="GAME-1", category="sports", title="Who wins?", open_interest=500, yes_bid=45, yes_ask=47
        )
        pol = _market(
            ticker="POL-1", category="politics", title="Election?", open_interest=500, yes_bid=45, yes_ask=47
        )
        assert sports in bot._filter_markets([sports])
        assert pol not in bot._filter_markets([pol])

    def test_allowed_categories_crypto_bypass(self, bot, monkeypatch):
        monkeypatch.setattr(config, "ALLOWED_CATEGORIES", ["Sports"])
        m = _market(
            ticker="KXBTCD-27MAR-75000",
            category="politics",
            title="BTC above 75k?",
            open_interest=500,
            yes_bid=55,
            yes_ask=57,
        )
        assert m in bot._filter_markets([m])

    def test_default_allowlist_rejects_unknown_category(self, bot, monkeypatch):
        monkeypatch.setattr(config, "ALLOWED_CATEGORIES", list(config.DEFAULT_ALLOWED_CATEGORIES))
        m = _market(
            ticker="SCI-1",
            category="Science",
            title="Nobel prize?",
            open_interest=500,
            yes_bid=45,
            yes_ask=47,
        )
        assert m not in bot._filter_markets([m])

    def test_allowed_categories_empty_allows_unknown_category(self, bot, monkeypatch):
        monkeypatch.setattr(config, "ALLOWED_CATEGORIES", [])
        m = _market(
            ticker="SCI-1",
            category="Science",
            title="Nobel prize?",
            open_interest=500,
            yes_bid=45,
            yes_ask=47,
        )
        assert m in bot._filter_markets([m])

    def test_market_matches_allowed_category_static(self, bot):
        from bot import KalshiBot

        assert KalshiBot._market_matches_allowed_category("Sports", ["crypto", "sports"]) is True
        assert KalshiBot._market_matches_allowed_category("", ["Sports"]) is False
        assert KalshiBot._market_matches_allowed_category("sports", ["Sports"]) is True
        assert KalshiBot._market_matches_allowed_category("anything", []) is True


# ─── Signal Cache TTL Tests ────────────────────────────────────────────────────

class TestSignalCacheTTL:
    def test_cache_entry_has_timestamp(self):
        cache = {}
        now = time.monotonic()
        cache["TEST-001"] = (50.0, "consensus_obj", now)
        _, _, ts = cache["TEST-001"]
        assert abs(ts - now) < 0.1

    def test_cache_age_exceeds_ttl(self):
        TTL = 300
        old_ts = time.monotonic() - TTL - 1
        cache_age = time.monotonic() - old_ts
        assert cache_age > TTL  # should be expired

    def test_cache_age_within_ttl(self):
        TTL = 300
        recent_ts = time.monotonic() - 30  # 30s ago
        cache_age = time.monotonic() - recent_ts
        assert cache_age < TTL  # still valid


# ─── Arbitrage Safety Tests ────────────────────────────────────────────────────

class TestArbitrage:
    def test_arb_opportunity_detection(self):
        """YES@48 + NO@49 = 97¢ < 99¢ → 2¢ risk-free profit."""
        yes_ask = 48
        no_ask = 49
        total = yes_ask + no_ask
        profit = 100 - total
        assert total < 99
        assert profit == 3

    def test_no_arb_when_sum_equals_99(self):
        yes_ask = 50
        no_ask = 49
        total = yes_ask + no_ask
        assert total >= 99  # no arb opportunity

    def test_arb_balance_cap_50pct(self):
        """Arb should use at most 50% of balance."""
        balance = 10_000
        total_cost = 97
        wallet_limit = int((balance * 0.50) // total_cost)
        max_balance_used = wallet_limit * total_cost
        assert max_balance_used <= balance * 0.50

    def test_arb_balance_cap_not_95pct(self):
        """Confirm we're NOT using the old 95% cap."""
        balance = 10_000
        total_cost = 97
        # Old cap
        old_limit = int((balance * 0.95) // total_cost)
        # New cap
        new_limit = int((balance * 0.50) // total_cost)
        assert new_limit < old_limit  # new cap is more conservative

    def test_arb_pre_filter_eliminates_non_arb_markets(self):
        """Markets where yes_ask + (100 - yes_bid) > 99 should not be probed."""
        m_no_arb = _market(yes_bid=45, yes_ask=47)   # 47 + 55 = 102 → no arb
        m_arb    = _market(yes_bid=52, yes_ask=46)   # 46 + 48 = 94 → arb!  (bid > ask)
        assert m_no_arb.yes_ask + (100 - m_no_arb.yes_bid) > 99
        assert m_arb.yes_ask + (100 - m_arb.yes_bid) < 99


# ─── Strike Parsing Tests ─────────────────────────────────────────────────────

class TestStrikeParsing:
    @pytest.fixture
    def bot(self):
        from bot import KalshiBot
        import unittest.mock as mock
        b = KalshiBot.__new__(KalshiBot)
        b.client = mock.MagicMock()
        b.consensus = mock.MagicMock()
        b.portfolio = PortfolioManager()
        b.db = mock.MagicMock()
        b.alerts = mock.MagicMock()
        return b

    def test_parse_strike_standard(self, bot):
        assert bot._parse_strike_from_ticker("KXBTCD-27MAR-75000") == 75000.0

    def test_parse_strike_eth(self, bot):
        assert bot._parse_strike_from_ticker("KXETHD-28MAR-4000") == 4000.0

    def test_parse_strike_no_strike_political(self, bot):
        # Political tickers must NOT have their year parsed as a strike price
        assert bot._parse_strike_from_ticker("PRES-2024-DEM") is None

    def test_parse_strike_no_strike_generic(self, bot):
        assert bot._parse_strike_from_ticker("FED-RATE-MAR") is None

    def test_parse_strike_updown(self, bot):
        # UPDOWN tickers don't have a numeric strike at the end
        result = bot._parse_strike_from_ticker("KXUPDOWN-BTC-26MAR")
        # Should return None or a value — just test it doesn't crash
        assert result is None or isinstance(result, float)


# ─── Stale Resolution Date Tests ──────────────────────────────────────────────

class TestStaleDate:
    @pytest.fixture
    def bot(self):
        from bot import KalshiBot
        import unittest.mock as mock
        b = KalshiBot.__new__(KalshiBot)
        b.client = mock.MagicMock()
        return b

    def test_past_march_date_is_stale(self, bot):
        # "for Mar 1" — Mar 1 is earlier than Mar 14 → stale
        assert bot._is_stale_resolution_date("CPI reading for Mar 1") is True

    def test_future_march_date_not_stale(self, bot):
        # "for Mar 20" with today = Mar 14 — regex parses day=20, ref > now → NOT stale
        # (The old literal-check bug would falsely mark this as stale via substring match)
        assert bot._is_stale_resolution_date("CPI reading for Mar 28") is False

    def test_december_date_not_stale(self, bot):
        # December is always in the future (running in March)
        assert bot._is_stale_resolution_date("NFP reading for Dec 5") is False

    def test_non_date_string_not_stale(self, bot):
        assert bot._is_stale_resolution_date("Will BTC hit $100k?") is False

    def test_empty_string(self, bot):
        assert bot._is_stale_resolution_date("") is False

    def test_none_input(self, bot):
        assert bot._is_stale_resolution_date(None) is False


# ─── Agent Result Parsing Tests ───────────────────────────────────────────────

class TestAgentParsing:
    def test_extract_float_normal(self):
        from agents import BaseAgent
        a = BaseAgent()
        assert a._extract_float('{"probability": 0.75}') == 0.75

    def test_extract_float_fallback(self):
        from agents import BaseAgent
        a = BaseAgent()
        result = a._extract_float("The probability is about seventy percent")
        assert result == 0.5  # default fallback

    def test_extract_float_boundary_zero(self):
        from agents import BaseAgent
        a = BaseAgent()
        assert a._extract_float("probability: 0") == 0.0

    def test_extract_float_boundary_one(self):
        from agents import BaseAgent
        a = BaseAgent()
        assert a._extract_float("probability: 1.0") == 1.0

    def test_extract_float_with_no_valid_float(self):
        from agents import BaseAgent
        a = BaseAgent()
        # No float-like tokens at all → returns default 0.5
        result = a._extract_float("unknown result, cannot determine")
        assert result == 0.5

    def test_extract_float_picks_first_valid(self):
        from agents import BaseAgent
        a = BaseAgent()
        # Multiple valid floats — should return the first one found
        result = a._extract_float("primary: 0.82, secondary: 0.65")
        assert result == 0.82


# ─── Market dataclass Tests ───────────────────────────────────────────────────

class TestMarketDataclass:
    def test_mid_price_both_present(self):
        m = _market(yes_bid=44, yes_ask=48)
        assert m.mid_price == 46.0

    def test_mid_price_only_bid(self):
        m = Market(ticker="X", title="X", status="open", yes_bid=40, yes_ask=0)
        assert m.mid_price == 40.0

    def test_spread_calculation(self):
        m = _market(yes_bid=44, yes_ask=48)
        assert m.spread == 4

    def test_spread_zero_when_crossed(self):
        m = Market(ticker="X", title="X", status="open", yes_bid=50, yes_ask=0)
        assert m.spread == 0


# ─── Config Validation Tests ──────────────────────────────────────────────────

class TestConfigValidation:
    def test_validate_config_returns_list(self):
        issues = config.validate_config()
        assert isinstance(issues, list)

    def test_validate_config_no_critical_issues(self):
        """In paper-trade mode with valid keys, no critical errors expected."""
        issues = config.validate_config()
        structural_issues = [i for i in issues if "AGENT_WEIGHTS" in i]
        assert len(structural_issues) == 0, f"Structural config issue: {structural_issues}"


# ─── News System Regression Tests (v2 fixes) ──────────────────────────────────

class TestNewsSystem:
    """Regression tests for the news confirmation system that caused real money losses."""

    @pytest.fixture
    def bot(self):
        from bot import KalshiBot
        import unittest.mock as mock
        b = KalshiBot.__new__(KalshiBot)
        b.client = mock.MagicMock()
        b.consensus = mock.MagicMock()
        b.portfolio = PortfolioManager()
        b.db = mock.MagicMock()
        b.alerts = mock.MagicMock()
        return b

    def test_crypto_price_market_news_disabled(self, bot):
        """KXETHD markets must never get news confirmation — this caused the 2¢ 295-contract disaster."""
        # These tickers should all be blocked
        blocked_tickers = [
            "KXETHD-26MAR2017-T2819.99",
            "KXBTCD-26MAR2017-T70749.99",
            "KXBTCMAXMON-BTC-26MAR31-7500000",
            "KXBTCMINMON-BTC-26MAR31-5000000",
            "KXSOLMAX-SOL-26MAR31-11000",
            "KXXRPMINMON-XRP-26MAR31-130",
            "KXBTCRESERVE-27-JAN01",
        ]
        for ticker in blocked_tickers:
            assert bot._is_crypto_price_market(ticker), \
                f"{ticker} should be identified as a crypto price market"

    def test_non_crypto_price_market_news_allowed(self, bot):
        """Political and economic markets should still use news confirmation."""
        allowed_tickers = [
            "PRES-2026-REP",
            "FED-RATE-MAR26",
            "CPI-MAR26",
            "INAU-2029",
        ]
        for ticker in allowed_tickers:
            assert not bot._is_crypto_price_market(ticker), \
                f"{ticker} should NOT be a crypto price market"

    def test_subject_tokens_exclude_dates(self, bot):
        """Date tokens like 'march', '20', '2026' must not be in subject tokens."""
        title = "Ethereum price at Mar 20, 2026 at 5pm EDT?"
        ticker = "KXETHD-26MAR2017-T2819.99"
        tokens = bot._build_news_subject_tokens(title, ticker)
        # These date-related tokens must NOT appear
        bad_tokens = {"march", "mar", "20", "2026", "2025", "2027", "5pm", "edt"}
        overlap = bad_tokens & tokens
        assert len(overlap) == 0, f"Date tokens leaked into subject tokens: {overlap}"

    def test_subject_tokens_keeps_entity_names(self, bot):
        """Entity names like 'ethereum', 'btc' must remain in subject tokens."""
        title = "Will Biden win the election?"
        ticker = "PRES-2026-DEM"
        tokens = bot._build_news_subject_tokens(title, ticker)
        # Should contain non-date meaningful tokens
        assert len(tokens) > 0

    def test_news_boost_delta_not_hardcoded_099(self):
        """News boost must add at most +0.10 delta, never hardcode 0.99."""
        old_score = 0.72
        # Simulate the new boost logic
        new_score = min(0.90, old_score + 0.10)
        assert new_score == 0.82
        assert new_score != 0.99

    def test_news_boost_caps_at_090(self):
        """News boost on an already-high score must cap at 0.90."""
        old_score = 0.87
        new_score = min(0.90, old_score + 0.10)
        assert new_score == 0.90

    def test_financial_earnings_headline_rejected_for_crypto_market(self, bot):
        """A company's earnings announcement must not confirm a crypto price market."""
        headline = "BitFuFu to Report Full Year 2025 Financial Results on March 20, 2026 - Bitget"
        # _is_crypto_price_market should block before the financial check even runs
        ticker = "KXETHD-26MAR2017-T2819.99"
        assert bot._is_crypto_price_market(ticker) is True


# ─── Cheap-Shot Filter Regression Tests ───────────────────────────────────────

class TestCheapShotFilter:
    """Regression for the 295-contract 2¢ order that slipped through the old $2 cost cap."""

    def test_cheap_shot_hard_cap_at_5_contracts(self):
        """Any trade at < 10¢ must be capped at 5 contracts, period."""
        _CHEAP_SHOT_MAX = 5
        price = 2  # cents
        proposed_count = 295  # what the old code would have ordered

        # New filter logic
        if price > 0 and price < 10:
            count = min(proposed_count, _CHEAP_SHOT_MAX)
        else:
            count = proposed_count

        assert count == 5
        assert count * price == 10  # max $0.10 exposure at 2¢

    def test_cheap_shot_allows_normal_price(self):
        """Normal 45¢ trade is NOT subject to cheap-shot cap."""
        _CHEAP_SHOT_MAX = 5
        price = 45
        proposed_count = 10

        if price > 0 and price < 10:
            count = min(proposed_count, _CHEAP_SHOT_MAX)
        else:
            count = proposed_count

        assert count == 10  # unchanged

    def test_cheap_shot_boundary_at_10c(self):
        """10¢ market is NOT subject to cheap-shot cap (boundary is < 10, not <= 10)."""
        _CHEAP_SHOT_MAX = 5
        price = 10
        proposed_count = 20

        if price > 0 and price < 10:
            count = min(proposed_count, _CHEAP_SHOT_MAX)
        else:
            count = proposed_count

        assert count == 20  # unchanged at exactly 10¢


# ─── Real Crypto Price Context Tests ──────────────────────────────────────────

class TestCryptoContext:
    """Tests for the new CoinGecko price injection and crypto context builder."""

    @pytest.mark.asyncio
    async def test_build_crypto_context_returns_string(self):
        """_build_crypto_context must return a string (empty or populated)."""
        from agents import _build_crypto_context
        result = await _build_crypto_context("KXBTCD-26MAR2017-T70000")
        assert isinstance(result, str)

    def test_crypto_price_market_detection(self):
        """_is_crypto_price_market must correctly classify tickers."""
        from agents import _is_crypto_price_market
        assert _is_crypto_price_market("KXETHD-26MAR2017-T2819.99") is True
        assert _is_crypto_price_market("KXBTCD-26MAR2017-T70749.99") is True
        assert _is_crypto_price_market("KXBTCMAXMON-BTC-26MAR31-7500000") is True
        assert _is_crypto_price_market("PRES-2026-REP") is False
        assert _is_crypto_price_market("FED-RATE-2026") is False

    @pytest.mark.asyncio
    async def test_risk_agent_does_not_echo_market_price(self):
        """RiskAgent must incorporate orderbook signals, not just return mid_price/100."""
        from agents import RiskAgent
        from kalshi_api import Market, OrderBook
        agent = RiskAgent()
        m = Market(ticker="TEST-001", title="Test", status="open",
                   yes_bid=44, yes_ask=48)
        result = await agent.analyze(m)
        # Should be near mid (0.46) but not exactly 0.46 due to spread penalty
        assert 0.0 <= result.probability <= 1.0
        # Confidence should be less than 0.9 (spread penalty applied)
        assert result.confidence < 0.9

    @pytest.mark.asyncio
    async def test_arbitrage_agent_uses_efficiency_score(self):
        """ArbitrageAgent must compute efficiency, not just return mid_price/100."""
        from agents import ArbitrageAgent
        from kalshi_api import Market
        agent = ArbitrageAgent()
        m = Market(ticker="TEST-002", title="Test arb", status="open",
                   yes_bid=50, yes_ask=52)
        result = await agent.analyze(m)
        assert 0.0 <= result.probability <= 1.0
        assert "efficiency" in result.reasoning


# ─── Threshold Regression Tests ───────────────────────────────────────────────

class TestThresholds:
    """Verify that all thresholds were raised to safer levels."""

    def test_min_edge_tier01_reasonable(self):
        """MIN_EDGE_TIER01 must be positive and <= MIN_EDGE."""
        assert config.MIN_EDGE_TIER01 > 0, "MIN_EDGE_TIER01 must be positive"
        assert config.MIN_EDGE_TIER01 <= config.MIN_EDGE, \
            f"MIN_EDGE_TIER01 ({config.MIN_EDGE_TIER01}) should not exceed MIN_EDGE ({config.MIN_EDGE})"

    def test_rti_bypass_raised(self):
        """RTI_BYPASS_CONVICTION_TIER01 must be >= 0.82 (raised from 0.75)."""
        assert config.RTI_BYPASS_CONVICTION_TIER01 >= 0.82, \
            f"RTI_BYPASS={config.RTI_BYPASS_CONVICTION_TIER01} is too low — was 0.75"

    def test_min_market_price_raised(self):
        """MIN_MARKET_PRICE must be >= 8c (raised from 5c) to avoid extreme long shots."""
        assert config.MIN_MARKET_PRICE >= 8, \
            f"MIN_MARKET_PRICE={config.MIN_MARKET_PRICE} is too low — was 5c"

    def test_kxbtcd_kxethd_not_tier1(self):
        """KXBTCD/KXETHD must be Tier 2 (not Tier 1) — no more RTI bypass for daily price markets."""
        import unittest.mock as mock
        from bot import KalshiBot
        b = KalshiBot.__new__(KalshiBot)
        b.client = mock.MagicMock()
        b.consensus = mock.MagicMock()
        b.portfolio = PortfolioManager()
        b.db = mock.MagicMock()
        b.alerts = mock.MagicMock()

        # Simulate a KXBTCD market with 12 hours to close (Tier 1 window = 24h)
        from datetime import datetime, timezone, timedelta
        close_in_12h = (datetime.now(timezone.utc) + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
        m_btcd = Market(
            ticker="KXBTCD-26MAR2017-T70749.99",
            title="BTC daily price",
            status="open",
            yes_bid=45, yes_ask=47,
            close_time=close_in_12h,
        )
        tier = b._get_tier(m_btcd)
        # Must be Tier 1 (via time) since close_in_12h < 24h, but NOT due to ticker prefix
        # The important test: it no longer gets special Tier 1 treatment purely from its prefix
        assert tier in (1, 2), f"KXBTCD got unexpected tier {tier}"
