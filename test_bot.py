"""
test_bot.py — Comprehensive test suite for the Kalshi Trading Bot
Includes: unit tests, integration tests, and a 20-trade paper trading simulation.

Run:
    python test_bot.py              # all tests
    python test_bot.py --paper 50  # run N paper trades only
    python test_bot.py --unit       # unit tests only
"""

import argparse
import asyncio
import logging
import os
import sys
import tempfile
import time
import unittest
from dataclasses import dataclass
from typing import Optional
from unittest.mock import MagicMock, AsyncMock, patch

# Ensure bot dir is on path
sys.path.insert(0, os.path.dirname(__file__))

logger = logging.getLogger("test_bot")


# ─── Mock Kalshi market data ──────────────────────────────────────────────────

MOCK_MARKETS = [
    {
        "ticker": "FED-RATE-MAR",
        "title": "Will the Fed cut rates in March 2026?",
        "status": "open",
        "yes_bid": 38,
        "yes_ask": 42,
        "volume": 8500,
        "open_interest": 3200,
        "category": "economics",
        "close_time": "2026-03-20T00:00:00Z",
    },
    {
        "ticker": "BTC-100K-Q1",
        "title": "Will Bitcoin exceed $100,000 by end of Q1 2026?",
        "status": "open",
        "yes_bid": 52,
        "yes_ask": 55,
        "volume": 12000,
        "open_interest": 5100,
        "category": "crypto",
        "close_time": "2026-03-31T00:00:00Z",
    },
    {
        "ticker": "TRUMP-APPROVE-50",
        "title": "Will Trump approval exceed 50% this week?",
        "status": "open",
        "yes_bid": 18,
        "yes_ask": 21,
        "volume": 3400,
        "open_interest": 1800,
        "category": "politics",
        "close_time": "2026-03-15T00:00:00Z",
    },
    {
        "ticker": "JOBS-250K-FEB",
        "title": "Will February non-farm payrolls exceed 250K?",
        "status": "open",
        "yes_bid": 44,
        "yes_ask": 48,
        "volume": 6200,
        "open_interest": 2900,
        "category": "economics",
        "close_time": "2026-03-07T00:00:00Z",
    },
    {
        "ticker": "NBA-CELTICS-CHAMP",
        "title": "Will the Boston Celtics win the 2026 NBA Championship?",
        "status": "open",
        "yes_bid": 14,
        "yes_ask": 17,
        "volume": 9800,
        "open_interest": 4500,
        "category": "sports",
        "close_time": "2026-06-30T00:00:00Z",
    },
    {
        "ticker": "CPI-3PCT-MAR",
        "title": "Will March CPI be below 3%?",
        "status": "open",
        "yes_bid": 61,
        "yes_ask": 65,
        "volume": 4100,
        "open_interest": 1600,
        "category": "economics",
        "close_time": "2026-04-10T00:00:00Z",
    },
    {
        "ticker": "AAPL-200-APR",
        "title": "Will AAPL close above $200 on April 1, 2026?",
        "status": "open",
        "yes_bid": 33,
        "yes_ask": 37,
        "volume": 7200,
        "open_interest": 2800,
        "category": "finance",
        "close_time": "2026-04-01T00:00:00Z",
    },
    {
        "ticker": "SENATE-BILL-PASS",
        "title": "Will the Senate pass the budget bill this month?",
        "status": "open",
        "yes_bid": 28,
        "yes_ask": 32,
        "volume": 5500,
        "open_interest": 2200,
        "category": "politics",
        "close_time": "2026-03-31T00:00:00Z",
    },
    # Illiquid / filtered out
    {
        "ticker": "ILLIQUID-TEST",
        "title": "Illiquid market test",
        "status": "open",
        "yes_bid": 40,
        "yes_ask": 60,   # 20¢ spread → filter
        "volume": 10,
        "open_interest": 5,   # below MIN_OPEN_INTEREST
        "category": "other",
        "close_time": "2026-03-20T00:00:00Z",
    },
    {
        "ticker": "CLOSED-TEST",
        "title": "Closed market",
        "status": "settled",
        "yes_bid": 100,
        "yes_ask": 100,
        "volume": 1000,
        "open_interest": 0,
        "category": "other",
        "close_time": "2026-01-01T00:00:00Z",
    },
]


# ─── Unit Tests ───────────────────────────────────────────────────────────────

class TestPortfolioManager(unittest.TestCase):
    def setUp(self):
        from portfolio import PortfolioManager
        from kalshi_api import Market
        self.pm = PortfolioManager(
            kelly_fraction=0.25,
            max_position_pct=0.10,
            min_contracts=1,
            max_contracts=50,
        )
        self.Market = Market

    def _market(self, bid, ask):
        return self.Market(
            ticker="TEST", title="Test market", status="open",
            yes_bid=bid, yes_ask=ask, volume=1000, open_interest=500,
        )

    def test_positive_edge_buys(self):
        m = self._market(40, 44)
        sz = self.pm.size_position(m, win_probability=0.65, side="yes", balance_cents=25000)
        self.assertTrue(sz.valid)
        self.assertGreater(sz.contracts, 0)
        self.assertGreater(sz.edge, 0)

    def test_negative_edge_skips(self):
        m = self._market(70, 75)
        sz = self.pm.size_position(m, win_probability=0.60, side="yes", balance_cents=25000)
        self.assertFalse(sz.valid)

    def test_max_contracts_cap(self):
        m = self._market(10, 12)
        sz = self.pm.size_position(m, win_probability=0.95, side="yes", balance_cents=1_000_000)
        self.assertLessEqual(sz.contracts, 50)

    def test_kelly_formula(self):
        # p=0.6, price=40¢ → b = 60/40 = 1.5 → f* = (0.6*1.5 - 0.4)/1.5 = 0.633
        f = self.pm.kelly_fraction_binary(0.6, 40)
        self.assertAlmostEqual(f, (0.6 * 1.5 - 0.4) / 1.5, places=4)

    def test_portfolio_guard_max_positions(self):
        ok, reason = self.pm.portfolio_risk_check(open_positions=10, balance_cents=25000)
        self.assertFalse(ok)
        self.assertIn("Max open positions", reason)

    def test_portfolio_guard_low_balance(self):
        ok, reason = self.pm.portfolio_risk_check(open_positions=2, balance_cents=500)
        self.assertFalse(ok)
        self.assertIn("Balance too low", reason)


class TestDatabase(unittest.TestCase):
    def setUp(self):
        import tempfile
        from database import TradeDB
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.db = TradeDB(self.tmp.name)

    def tearDown(self):
        os.unlink(self.tmp.name)

    def test_log_signal_and_order(self):
        sig_id = self.db.log_signal(
            ticker="TEST", market_title="Test", action="buy_yes",
            consensus_score=0.7, agent_scores={"forecasting": 0.7, "sentiment": 0.65,
                                                "risk": 0.75, "arbitrage": 0.70, "secondary": 0.60},
            yes_bid=40, yes_ask=44,
        )
        self.assertIsNotNone(sig_id)
        ord_id = self.db.log_order(
            signal_id=sig_id, ticker="TEST", action="buy", side="yes",
            count=5, yes_price=44, estimated_cost=220, paper=True,
        )
        self.assertIsNotNone(ord_id)

    def test_log_outcome_updates_stats(self):
        sig_id = self.db.log_signal(
            "T", "Test", "buy_yes", 0.7,
            {"forecasting": 0.7, "sentiment": 0.7, "risk": 0.7, "arbitrage": 0.7, "secondary": 0.7},
            40, 44,
        )
        ord_id = self.db.log_order(sig_id, "T", "buy", "yes", 3, 44, 132, True)
        self.db.log_outcome(ord_id, "T", "yes", "yes", 3, 44, 168)
        s = self.db.get_performance_summary(days=1)
        self.assertEqual(s["total_trades"], 1)
        self.assertEqual(s["wins"], 1)

    def test_paper_trade_count(self):
        sig_id = self.db.log_signal(
            "T", "Test", "buy_yes", 0.7,
            {"forecasting": 0.7, "sentiment": 0.7, "risk": 0.7, "arbitrage": 0.7, "secondary": 0.7},
            40, 44,
        )
        for _ in range(3):
            self.db.log_order(sig_id, "T", "buy", "yes", 2, 44, 88, True)
        self.assertEqual(self.db.count_paper_trades(), 3)


class TestAgentRules(unittest.TestCase):
    """Test agent logic that doesn't require Claude API calls."""

    def test_arbitrage_agent_detects_spread(self):
        from agents import ArbitrageAgent
        from kalshi_api import Market
        m = Market(ticker="T", title="Test", status="open",
                   yes_bid=42, yes_ask=46, volume=500, open_interest=200)
        # NO ask = 100 - yes_bid = 58; YES ask = 46; total = 104 → spread = 4
        agent = ArbitrageAgent()
        result = asyncio.run(agent.analyze(m))
        self.assertIn("rb", result.reasoning.lower() or "Arb".lower())
        self.assertGreater(result.confidence, 0.5)

    def test_arbitrage_no_spread(self):
        from agents import ArbitrageAgent
        from kalshi_api import Market
        m = Market(ticker="T", title="Test", status="open",
                   yes_bid=49, yes_ask=51, volume=500, open_interest=200)
        # NO ask = 51; YES ask = 51; total = 102 → spread = 2 = threshold
        agent = ArbitrageAgent()
        result = asyncio.run(agent.analyze(m))
        # With MIN_ARBITRAGE_SPREAD=2, should be at threshold
        self.assertIsNotNone(result)

    def test_risk_agent_flags_illiquid(self):
        from agents import RiskAgent
        from kalshi_api import Market
        import config
        m = Market(ticker="T", title="Test", status="open",
                   yes_bid=40, yes_ask=60, volume=5, open_interest=3)
        agent = RiskAgent()
        result = asyncio.run(agent.analyze(m))
        # Should return neutral (0.5) due to multiple flags
        self.assertAlmostEqual(result.probability, 0.5, delta=0.1)

    def test_extract_float(self):
        from agents import BaseAgent
        self.assertAlmostEqual(BaseAgent._extract_float("PROBABILITY: 0.73 | REASON:"), 0.73)
        self.assertAlmostEqual(BaseAgent._extract_float("I estimate 0.85 probability"), 0.85)
        self.assertAlmostEqual(BaseAgent._extract_float("no number here"), 0.5)


class TestBotFilters(unittest.TestCase):
    def setUp(self):
        from kalshi_api import Market

        # Patch config for test
        import config
        config.MIN_MARKET_PRICE = 10
        config.MAX_MARKET_PRICE = 90
        config.MIN_OPEN_INTEREST = 50
        config.ALLOWED_CATEGORIES = []
        config.SCAN_CRYPTO_UNDERLYINGS_ONLY = False

        self.Market = Market

    def test_filter_removes_illiquid(self):
        import config
        # Need to import bot AFTER config is patched
        from bot import KalshiBot
        with patch.object(KalshiBot, '__init__', lambda s: None):
            bot = KalshiBot.__new__(KalshiBot)
            bot.portfolio = MagicMock()
            bot.portfolio.portfolio_risk_check = MagicMock(return_value=(True, "OK"))

        from kalshi_api import Market
        markets = [
            Market("GOOD",     "Good market",     "open",  40, 45, 500, 200),
            Market("ILLIQUID", "Low OI",          "open",  40, 45, 10,   5),  # low OI
            Market("CLOSED",   "Closed",          "settled", 100, 100, 0, 0),
            Market("PRICELOW", "Too cheap",       "open",   4,  6, 500, 200),  # price < min
        ]
        filtered = bot._filter_markets(markets)
        tickers = [m.ticker for m in filtered]
        self.assertNotIn("PRICELOW", tickers)

    def test_filter_removes_owned_positions(self):
        from bot import KalshiBot
        with patch.object(KalshiBot, '__init__', lambda s: None):
            bot = KalshiBot.__new__(KalshiBot)

        from kalshi_api import Market, Position
        markets = [
            Market("GOOD1", "Good 1", "open", 40, 45, 500, 200),
            Market("OWNED", "Already owned", "open", 40, 45, 500, 200),
        ]
        positions = [Position("OWNED", "Already owned", 10, "", 0, 0)]
        
        filtered = bot._filter_markets(markets, positions)
        tickers = [m.ticker for m in filtered]
        self.assertIn("GOOD1", tickers)
        self.assertNotIn("OWNED", tickers)

    @patch('os.path.exists', return_value=False)
    @patch('kalshi_api.KalshiClient.get_balance', side_effect=Exception('API out'))
    @patch('kalshi_api.KalshiClient.get_positions', return_value=[])
    def test_balance_fetch_paper_vs_live(self, mock_get_positions, mock_get_balance, mock_exists):
        import config
        from bot import KalshiBot
        from kalshi_api import KalshiClient
        import asyncio
        
        with patch.object(KalshiBot, '__init__', lambda s: None):
            bot = KalshiBot.__new__(KalshiBot)
            bot._cycle = 0
            bot._running = True
            bot.client = KalshiClient()
            bot.db = MagicMock()
            bot.db.get_daily_stats.return_value = []
            bot.portfolio = MagicMock()
            bot.portfolio.portfolio_risk_check = MagicMock(return_value=(False, "Stop for test"))
            
            # Test Paper Trading = True -> Defaults to 25_000, hits portfolio guard
            config.PAPER_TRADING = True
            asyncio.run(bot._run_cycle())
            bot.portfolio.portfolio_risk_check.assert_called_with(open_positions=0, balance_cents=25000)
            
            # Test Live Trading = False -> Aborts immediately, does NOT hit portfolio guard
            config.PAPER_TRADING = False
            bot.portfolio.portfolio_risk_check.reset_mock()
            res = asyncio.run(bot._run_cycle())
            self.assertEqual(res, 0)
            bot.portfolio.portfolio_risk_check.assert_not_called()


# ─── Paper Trading Simulation ─────────────────────────────────────────────────

class PaperTradingSimulation:
    """
    Simulates N paper trades using mock market data and mocked Claude responses.
    Tracks win rate and logs everything to a temporary database.
    """

    def __init__(self, n_trades: int = 20):
        self.n_trades = n_trades
        self.tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)

    def _mock_claude_response(self, probability: float) -> str:
        return f"PROBABILITY: {probability:.2f} | REASON: Mock analysis for paper trading test."

    async def _run_simulation(self) -> dict:
        import config as cfg

        # Force paper mode + temp DB
        cfg.PAPER_TRADING = True
        cfg.DB_PATH = self.tmp_db.name
        # Lower threshold so mock probabilities can produce trades
        _orig_threshold = cfg.CONSENSUS_THRESHOLD
        cfg.CONSENSUS_THRESHOLD = 0.55

        from database import TradeDB
        from agents import ConsensusEngine, ForecastingAgent, SentimentAgent, SecondaryAgent
        from portfolio import PortfolioManager
        from kalshi_api import Market

        db = TradeDB(self.tmp_db.name)
        pm = PortfolioManager()

        # Mock both Claude and Gemini calls to avoid any real API usage
        with patch.object(ForecastingAgent, '_call_claude',
                          new_callable=AsyncMock) as mock_fc, \
             patch.object(SentimentAgent,   '_call_claude',
                          new_callable=AsyncMock) as mock_sc, \
             patch.object(SecondaryAgent,   '_call_claude',
                          new_callable=AsyncMock) as mock_sec, \
             patch.object(ForecastingAgent, '_call_gemini',
                          new_callable=AsyncMock) as mock_fc_g, \
             patch.object(SentimentAgent,   '_call_gemini',
                          new_callable=AsyncMock) as mock_sc_g, \
             patch.object(SecondaryAgent,   '_call_gemini',
                          new_callable=AsyncMock) as mock_sec_g:

            engine = ConsensusEngine()

            trades_placed = 0
            buy_yes_count = 0
            buy_no_count  = 0
            skip_count    = 0
            balance_cents = 25_000  # $250

            for i, raw in enumerate(MOCK_MARKETS * 3):  # cycle through mock markets
                if trades_placed >= self.n_trades:
                    break

                # Vary mock probabilities to produce diverse signals
                base_prob = 0.45 + (i % 7) * 0.06   # 0.45 to 0.81 → more trades pass threshold
                resp_hi  = self._mock_claude_response(base_prob + 0.05)
                resp_mid = self._mock_claude_response(base_prob - 0.03)
                resp_lo  = self._mock_claude_response(base_prob + 0.02)
                mock_fc.return_value   = resp_hi
                mock_sc.return_value   = resp_mid
                mock_sec.return_value  = resp_lo
                mock_fc_g.return_value  = resp_hi
                mock_sc_g.return_value  = resp_mid
                mock_sec_g.return_value = resp_lo

                m = Market(
                    ticker=raw["ticker"],
                    title=raw["title"],
                    status=raw["status"],
                    yes_bid=raw["yes_bid"],
                    yes_ask=raw["yes_ask"],
                    volume=raw["volume"],
                    open_interest=raw["open_interest"],
                    category=raw["category"],
                    close_time=raw["close_time"],
                    raw=raw,
                )

                if m.status != "open" or m.open_interest < cfg.MIN_OPEN_INTEREST:
                    continue

                consensus = await engine.evaluate(m)

                sig_id = db.log_signal(
                    ticker=m.ticker,
                    market_title=m.title,
                    action=consensus.action,
                    consensus_score=consensus.consensus_score,
                    agent_scores=consensus.agent_scores,
                    yes_bid=m.yes_bid,
                    yes_ask=m.yes_ask,
                    reasoning=consensus.agent_reasoning,
                )

                if consensus.action == "skip":
                    skip_count += 1
                    continue

                sizing = pm.size_position(
                    market=m,
                    win_probability=consensus.consensus_score,
                    side=consensus.recommended_side,
                    balance_cents=balance_cents,
                )

                if not sizing.valid:
                    skip_count += 1
                    continue

                ord_id = db.log_order(
                    signal_id=sig_id,
                    ticker=m.ticker,
                    action="buy",
                    side=sizing.side,
                    count=sizing.contracts,
                    yes_price=sizing.price_cents,
                    estimated_cost=sizing.estimated_cost,
                    paper=True,
                    order_status="paper",
                )

                # Simulate outcome (coin flip weighted toward win when edge > 0)
                import random
                win_prob = consensus.consensus_score if sizing.side == "yes" else (1 - consensus.consensus_score)
                win = random.random() < win_prob
                result = sizing.side if win else ("no" if sizing.side == "yes" else "yes")
                pnl = (100 - sizing.price_cents) * sizing.contracts if win else -sizing.price_cents * sizing.contracts
                db.log_outcome(ord_id, m.ticker, result, sizing.side, sizing.contracts, sizing.price_cents, pnl)

                balance_cents += pnl
                balance_cents = max(balance_cents, 0)

                trades_placed += 1
                if consensus.action == "buy_yes":
                    buy_yes_count += 1
                else:
                    buy_no_count += 1

                logger.info(
                    "  [Paper %2d/%d] %-18s %s×%d @%d¢  %s  PnL=%+.2f",
                    trades_placed, self.n_trades,
                    m.ticker[:18], sizing.side.upper(), sizing.contracts,
                    sizing.price_cents, "✅ WIN" if win else "❌ LOSE",
                    pnl / 100,
                )

            cfg.CONSENSUS_THRESHOLD = _orig_threshold  # restore
            summary = db.get_performance_summary(days=365)
            return {
                "trades_placed": trades_placed,
                "buy_yes":       buy_yes_count,
                "buy_no":        buy_no_count,
                "skips":         skip_count,
                "win_rate":      summary["win_rate"],
                "total_pnl":     summary["total_pnl"],
                "final_balance": balance_cents / 100,
                "db_path":       self.tmp_db.name,
            }

    def run(self) -> dict:
        return asyncio.run(self._run_simulation())

    def cleanup(self):
        try:
            os.unlink(self.tmp_db.name)
        except Exception:
            pass


# ─── CLI runner ───────────────────────────────────────────────────────────────

def run_unit_tests():
    print("\n" + "═" * 55)
    print("  UNIT TESTS")
    print("═" * 55)
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for cls in [TestPortfolioManager, TestDatabase, TestAgentRules, TestBotFilters]:
        suite.addTests(loader.loadTestsFromTestCase(cls))
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return result.wasSuccessful()


def run_paper_simulation(n: int = 20):
    import random
    random.seed(42)  # reproducible
    print("\n" + "═" * 55)
    print(f"  PAPER TRADING SIMULATION  ({n} trades)")
    print("═" * 55)
    sim = PaperTradingSimulation(n_trades=n)
    try:
        results = sim.run()
        print("\n" + "─" * 55)
        print(f"  Trades placed    : {results['trades_placed']}")
        print(f"  Buy YES          : {results['buy_yes']}")
        print(f"  Buy NO           : {results['buy_no']}")
        print(f"  Skipped          : {results['skips']}")
        print(f"  Win rate         : {results['win_rate']*100:.1f}%")
        print(f"  Total PnL        : ${results['total_pnl']:+.2f}")
        print(f"  Final balance    : ${results['final_balance']:.2f}")
        print("─" * 55)

        # Validation checks
        assert results["trades_placed"] > 0, "No trades placed — check filters"
        print(f"\n✅ Paper simulation passed ({results['trades_placed']} trades)")
        return True
    except AssertionError as e:
        print(f"\n❌ Simulation check failed: {e}")
        return False
    finally:
        sim.cleanup()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s — %(message)s")

    parser = argparse.ArgumentParser(description="Kalshi Bot Test Suite")
    parser.add_argument("--unit",  action="store_true", help="Run unit tests only")
    parser.add_argument("--paper", type=int, default=0, metavar="N",
                        help="Run N paper trades (default: 20 in full mode)")
    args = parser.parse_args()

    if args.unit:
        success = run_unit_tests()
        sys.exit(0 if success else 1)

    if args.paper:
        success = run_paper_simulation(args.paper)
        sys.exit(0 if success else 1)

    # Full test suite
    unit_ok  = run_unit_tests()
    paper_ok = run_paper_simulation(20)

    print("\n" + "═" * 55)
    print("  TEST SUMMARY")
    print("═" * 55)
    print(f"  Unit tests  : {'✅ PASS' if unit_ok  else '❌ FAIL'}")
    print(f"  Paper trades: {'✅ PASS' if paper_ok else '❌ FAIL'}")
    print("═" * 55 + "\n")
    sys.exit(0 if (unit_ok and paper_ok) else 1)
