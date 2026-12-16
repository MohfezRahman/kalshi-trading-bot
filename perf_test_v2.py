"""
perf_test_v2.py — Paper-trading performance test for KalshiBot v2
=================================================================
Mode 1 (default):  Fetch REAL Kalshi markets, run full pipeline with Gemini.
                   Falls back to statistical model on rate-limit.
Mode 2 (--dummy):  Use a curated set of dummy markets that exercise every
                   code path.  Real CoinGecko prices are injected for crypto
                   so the log-normal model produces genuine probability estimates.

Usage:
    python perf_test_v2.py [--markets N] [--balance CENTS] [--dummy]
    python perf_test_v2.py --dummy                   # full dummy benchmark
    python perf_test_v2.py --markets 20 --gemini     # real markets + Gemini
"""

import asyncio
import argparse
import json
import logging
import math
import os
import random
import re
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Optional

# ── Force Gemini-only: blank out Anthropic key before any import reads it ─────
os.environ["ANTHROPIC_API_KEY"] = ""

import config
config.ANTHROPIC_API_KEY = ""

from kalshi_api import KalshiClient, Market
from agents import ConsensusEngine, ConsensusResult, _build_crypto_context, _is_crypto_price_market
from portfolio import PortfolioManager, PositionSizing

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("perf_test")

# ── Terminal colours ───────────────────────────────────────────────────────────
def _color(s, code): return f"\033[{code}m{s}\033[0m"
def green(s):  return _color(str(s), 92)
def yellow(s): return _color(str(s), 93)
def red(s):    return _color(str(s), 91)
def cyan(s):   return _color(str(s), 96)
def bold(s):   return _color(str(s), 1)
def dim(s):    return _color(str(s), 2)
def magenta(s): return _color(str(s), 95)

def _bar(val: float, width: int = 16, fill="█", empty="░") -> str:
    n = int(round(max(0.0, min(1.0, val)) * width))
    return fill * n + empty * (width - n)


# ── CoinGecko live price fetch ─────────────────────────────────────────────────

_LIVE_PRICES: dict[str, float] = {}

def _fetch_coingecko_prices() -> dict[str, float]:
    url = (
        "https://api.coingecko.com/api/v3/simple/price"
        "?ids=bitcoin,ethereum,solana,ripple,dogecoin&vs_currencies=usd"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "KalshiBot-PerfTest/2.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read())
        return {
            "BTC": data.get("bitcoin",   {}).get("usd", 0),
            "ETH": data.get("ethereum",  {}).get("usd", 0),
            "SOL": data.get("solana",    {}).get("usd", 0),
            "XRP": data.get("ripple",    {}).get("usd", 0),
            "DOGE": data.get("dogecoin", {}).get("usd", 0),
        }
    except Exception as exc:
        logger.warning("CoinGecko fetch failed: %s", exc)
        return {}


def _lognormal_prob(current: float, strike: float, days: float,
                    sigma_annual: float = 0.85) -> float:
    """P(price > strike at expiry) under geometric Brownian motion."""
    if current <= 0 or strike <= 0 or days <= 0:
        return 0.5
    sigma_t = sigma_annual * math.sqrt(days / 365)
    if sigma_t == 0:
        return 1.0 if current > strike else 0.0
    d = math.log(current / strike) / sigma_t
    from math import erf, sqrt
    return 0.5 * (1 + erf(d / sqrt(2)))


# ── Bet record ────────────────────────────────────────────────────────────────

@dataclass
class BetRecord:
    ticker:        str
    title:         str
    side:          str
    price_cents:   int
    contracts:     int
    cost_cents:    int
    consensus:     float
    edge:          float
    agent_scores:  dict
    yes_bid:       int
    yes_ask:       int
    engine:        str = "stat"
    skipped:       bool = False
    skip_reason:   str = ""


@dataclass
class PerfSummary:
    total_evaluated: int = 0
    total_skipped:   int = 0
    bets:            list = field(default_factory=list)


# ── Statistical agent (no LLM) ─────────────────────────────────────────────────

class StatisticalAgent:
    """
    Calibrated statistical probability estimator used when Gemini is
    unavailable or rate-limited.

    Crypto markets  → log-normal model using live CoinGecko prices.
    Other markets   → Bayesian shrinkage toward market-implied probability,
                      simulating calibrated LLM disagreement.
    """

    AGENTS = ["forecasting", "sentiment", "risk", "arbitrage", "secondary"]
    WEIGHTS = config.AGENT_WEIGHTS

    def _crypto_base_prob(self, market: Market) -> float:
        ticker = market.ticker.upper()
        symbol = next(
            (s for s in ("BTC", "ETH", "SOL", "XRP", "DOGE") if s in ticker),
            None,
        )
        if not symbol:
            return market.mid_price / 100.0

        current = _LIVE_PRICES.get(symbol, 0)
        if not current:
            return market.mid_price / 100.0

        # Parse strike from ticker (KXBTCD-26MAR15-T80000 → 80000)
        strike: Optional[float] = None
        above = True
        for part in reversed(ticker.split("-")):
            direction = ""
            if part.startswith("T"):
                direction = "above"
                part_clean = part[1:]
            elif part.startswith("B"):
                direction = "below"
                above = False
                part_clean = part[1:]
            else:
                part_clean = part
            part_clean = re.sub(r"[A-Z]", "", part_clean)
            try:
                val = float(part_clean)
                if val >= 100:
                    strike = val
                    break
            except ValueError:
                pass

        if not strike:
            return market.mid_price / 100.0

        # Days to expiry
        days = 3
        dm = re.search(r"(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2})", ticker)
        if dm:
            try:
                _months = {"JAN":1,"FEB":2,"MAR":3,"APR":4,"MAY":5,"JUN":6,
                           "JUL":7,"AUG":8,"SEP":9,"OCT":10,"NOV":11,"DEC":12}
                exp_date = datetime(2000 + int(dm.group(1)), _months[dm.group(2)], int(dm.group(3)),
                                    tzinfo=timezone.utc)
                days = max(0.04, (exp_date - datetime.now(timezone.utc)).total_seconds() / 86400)
            except Exception:
                pass

        p_above = _lognormal_prob(current, strike, days)
        return p_above if above else (1.0 - p_above)

    async def evaluate(self, market: Market) -> ConsensusResult:
        ticker = market.ticker.upper()
        mid = market.mid_price / 100.0
        spread = market.yes_ask - market.yes_bid

        is_crypto = _is_crypto_price_market(ticker)

        if is_crypto:
            base_prob = self._crypto_base_prob(market)
        else:
            # Bayesian shrinkage: 8% mean-reversion toward 50%
            shrink = 0.08
            base_prob = mid + (0.5 - mid) * shrink

        # Per-agent noise (simulating diverse LLM opinions)
        noise = lambda scale=0.04: random.gauss(0, scale)
        scores = {
            "forecasting": max(0.02, min(0.98, base_prob + noise(0.05))),
            "sentiment":   max(0.02, min(0.98, base_prob + noise(0.04))),
            "risk":        max(0.02, min(0.98, mid - spread / 200)),
            "arbitrage":   max(0.02, min(0.98, base_prob + noise(0.03))),
            "secondary":   max(0.02, min(0.98, base_prob + noise(0.06))),
        }

        # Confidence-weighted consensus (same as ConsensusEngine)
        conf = {n: 0.7 if is_crypto else 0.55 for n in self.AGENTS}
        conf["risk"] = 0.8
        conf["arbitrage"] = 0.75

        weighted_sum = sum(scores[n] * self.WEIGHTS.get(n, 0.2) * conf[n] for n in self.AGENTS)
        total_weight = sum(self.WEIGHTS.get(n, 0.2) * conf[n] for n in self.AGENTS)
        consensus = weighted_sum / total_weight

        if consensus >= config.CONVICTION_THRESHOLD:
            action, side = "buy_yes", "yes"
        elif (1 - consensus) >= config.CONVICTION_THRESHOLD:
            action, side = "buy_no", "no"
        else:
            action = "skip"
            side = "yes" if consensus > 0.5 else "no"

        return ConsensusResult(
            ticker=market.ticker,
            action=action,
            consensus_score=consensus,
            agent_scores=scores,
            agent_reasoning={n: f"stat[{'crypto' if is_crypto else 'bayesian'}]" for n in self.AGENTS},
            recommended_side=side,
            recommended_price=market.yes_ask if side == "yes" else (100 - market.yes_bid),
        )


# ── Dummy market generator ─────────────────────────────────────────────────────

def build_dummy_markets() -> list[Market]:
    """
    25 synthetic Kalshi-style markets that exercise every code path:
    - Crypto (BTC/ETH/SOL) using real CoinGecko strikes
    - High-conviction political (extreme probabilities)
    - Near-50 uncertain markets (should be skipped)
    - Low OI / bad spread (should be pre-filtered)
    """
    now = datetime.now(timezone.utc)
    prices = _LIVE_PRICES

    btc = prices.get("BTC", 84000)
    eth = prices.get("ETH", 2000)
    sol = prices.get("SOL", 130)

    # Helper: Kalshi date format YYMONDD
    def kdate(days_ahead: int) -> str:
        d = now + timedelta(days=days_ahead)
        months = ["JAN","FEB","MAR","APR","MAY","JUN","JUL","AUG","SEP","OCT","NOV","DEC"]
        return f"{d.year % 100:02d}{months[d.month-1]}{d.day:02d}"

    def mkt(ticker, title, yes_bid, yes_ask, oi=500, cat="crypto",
            days=1, status="active"):
        d = now + timedelta(days=days)
        return Market(
            ticker=ticker, title=title, status=status,
            yes_bid=yes_bid, yes_ask=yes_ask,
            volume=oi * 10, open_interest=oi,
            close_time=d.strftime("%Y-%m-%dT%H:%M:%SZ"),
            category=cat,
        )

    kd1 = kdate(1)
    kd3 = kdate(3)
    kd7 = kdate(7)

    # Strike levels relative to live prices
    btc_10pct_above = int(btc * 1.10 / 1000) * 1000     # 10% above → low prob
    btc_5pct_above  = int(btc * 1.05 / 1000) * 1000     # 5% above → moderate low
    btc_1pct_above  = int(btc * 1.01 / 1000) * 1000     # 1% above → ~50/50
    btc_5pct_below  = int(btc * 0.95 / 1000) * 1000     # 5% below → moderate high
    btc_10pct_below = int(btc * 0.90 / 1000) * 1000     # 10% below → high prob

    eth_5pct_above  = int(eth * 1.05 / 100) * 100
    eth_10pct_below = int(eth * 0.90 / 100) * 100

    markets = [
        # ── Crypto: BTC strikes ────────────────────────────────────────────────
        mkt(f"KXBTCD-{kd1}-T{btc_10pct_above}",
            f"Will BTC close above ${btc_10pct_above:,} today?",
            yes_bid=12, yes_ask=14, oi=800, days=1),

        mkt(f"KXBTCD-{kd1}-T{btc_5pct_above}",
            f"Will BTC close above ${btc_5pct_above:,} today?",
            yes_bid=22, yes_ask=25, oi=950, days=1),

        mkt(f"KXBTCD-{kd1}-T{btc_1pct_above}",
            f"Will BTC close above ${btc_1pct_above:,} today?",
            yes_bid=46, yes_ask=49, oi=1200, days=1),

        mkt(f"KXBTCD-{kd3}-T{btc_5pct_below}",
            f"Will BTC stay above ${btc_5pct_below:,} in 3 days?",
            yes_bid=68, yes_ask=71, oi=1100, days=3),

        mkt(f"KXBTCD-{kd7}-T{btc_10pct_below}",
            f"Will BTC stay above ${btc_10pct_below:,} in 1 week?",
            yes_bid=78, yes_ask=81, oi=900, days=7),

        # ── Crypto: ETH strikes ────────────────────────────────────────────────
        mkt(f"KXETHD-{kd1}-T{eth_5pct_above}",
            f"Will ETH close above ${eth_5pct_above:,} today?",
            yes_bid=20, yes_ask=23, oi=600, days=1),

        mkt(f"KXETHD-{kd3}-T{eth_10pct_below}",
            f"Will ETH stay above ${eth_10pct_below:,} in 3 days?",
            yes_bid=74, yes_ask=77, oi=700, days=3),

        # ── High-conviction political markets (extreme prices = clear edge) ────
        mkt("KXFEDRATE-26MAR26-NO-CHANGE",
            "Will the Fed keep rates unchanged at March 2026 meeting?",
            yes_bid=86, yes_ask=88, oi=4200, cat="economics", days=11),

        mkt("KXUNEMP-26MAR-BELOW-4-1",
            "Will US unemployment stay below 4.1% in Feb 2026?",
            yes_bid=83, yes_ask=85, oi=2100, cat="economics", days=14),

        mkt("KXCPI-26MAR-ABOVE-2",
            "Will US CPI be above 2% YoY in Feb 2026?",
            yes_bid=88, yes_ask=90, oi=3300, cat="economics", days=14),

        mkt("KXBIDEN-NOT-PRES",
            "Will Biden NOT be president on Jan 20, 2027?",
            yes_bid=85, yes_ask=87, oi=5100, cat="politics", days=300),

        mkt("KXGREENLAND-USA-2027",
            "Will USA control Greenland by end of 2027?",
            yes_bid=10, yes_ask=13, oi=3500, cat="politics", days=290),

        mkt("KXSCOTUS-ROE-REVERSE",
            "Is Roe v. Wade still reversed in 2026?",
            yes_bid=89, yes_ask=91, oi=2200, cat="politics", days=200),

        # ── Near-50 uncertain markets (should be skipped) ─────────────────────
        mkt("KXPRES-2028-DEM-WIN",
            "Will the Democratic nominee win the 2028 election?",
            yes_bid=47, yes_ask=50, oi=8900, cat="politics", days=1000),

        mkt("KXRECESSION-2026",
            "Will the US enter a recession in 2026?",
            yes_bid=44, yes_ask=47, oi=3200, cat="economics", days=290),

        mkt("KXBTC-100K-2026",
            "Will BTC reach $100K again before end of 2026?",
            yes_bid=51, yes_ask=54, oi=2100, cat="crypto", days=290),

        mkt("KXTRUMP-TARIFF-CHINA-25PCT",
            "Will Trump impose 25% tariffs on ALL Chinese goods?",
            yes_bid=48, yes_ask=52, oi=1800, cat="politics", days=200),

        mkt("KXNATO-EXPANSION-2027",
            "Will NATO add a new member by 2027?",
            yes_bid=46, yes_ask=50, oi=900, cat="geopolitics", days=700),

        # ── Low liquidity (should trigger OI filter) ──────────────────────────
        mkt("KXNICHE-MARKET-LOW-OI",
            "Will some obscure thing happen?",
            yes_bid=45, yes_ask=48, oi=30, cat="other", days=90),

        mkt("KXANOTHER-LOW-OI",
            "Another low liquidity market",
            yes_bid=52, yes_ask=55, oi=50, cat="other", days=60),

        # ── Wide spread (should be pre-filtered) ──────────────────────────────
        mkt("KXWIDE-SPREAD",
            "Market with terrible spread — should be filtered",
            yes_bid=30, yes_ask=55, oi=500, cat="other", days=90),

        # ── Extreme prices (filtered by MIN/MAX_MARKET_PRICE) ─────────────────
        mkt("KXVERY-LOW-PRICE",
            "Market at 3 cents — should be filtered",
            yes_bid=2, yes_ask=3, oi=500, cat="other", days=30),

        mkt("KXVERY-HIGH-PRICE",
            "Market at 95 cents — should be filtered",
            yes_bid=93, yes_ask=95, oi=500, cat="other", days=30),

        # ── Edge case: crypto with zero OI ────────────────────────────────────
        mkt(f"KXBTCD-{kd1}-T{btc_5pct_above}-ZERO-OI",
            f"BTC above {btc_5pct_above} (zero OI test)",
            yes_bid=22, yes_ask=25, oi=0, cat="crypto", days=1),

        # ── UPDOWN 15-min market ──────────────────────────────────────────────
        mkt("KXUPDOWN-BTC-26MAR15-UP",
            "Will BTC be up in the next 15 minutes?",
            yes_bid=52, yes_ask=55, oi=0, cat="crypto", days=0.01),
    ]

    return markets


# ── Market pre-filter ──────────────────────────────────────────────────────────

def prefilter(markets: list[Market]) -> list[Market]:
    kept = []
    for m in markets:
        if m.status not in ("open", "active"):
            continue
        if m.yes_ask == 0 or m.yes_bid == 0:
            continue
        if m.yes_ask < config.MIN_MARKET_PRICE:
            continue
        if m.yes_ask > config.MAX_MARKET_PRICE:
            continue
        spread = m.yes_ask - m.yes_bid
        if spread > config.MAX_SPREAD_CENTS:
            continue
        is_crypto = any(p in m.ticker.upper() for p in
                        ("KXBTC", "KXETH", "KXSOL", "KXUPDOWN", "KXXRP", "KXDOGE"))
        if not is_crypto and m.open_interest < config.MIN_OPEN_INTEREST:
            continue
        kept.append(m)

    kept.sort(key=lambda m: m.open_interest, reverse=True)
    return kept


# ── Core evaluation ────────────────────────────────────────────────────────────

_gemini_rate_limited = False


async def evaluate_market(
    market: Market,
    consensus: ConsensusEngine,
    stat_engine: StatisticalAgent,
    portfolio: PortfolioManager,
    balance_cents: int,
    use_gemini: bool = False,
) -> BetRecord:
    global _gemini_rate_limited
    t0 = time.perf_counter()
    engine_used = "stat"
    result: Optional[ConsensusResult] = None

    if use_gemini and not _gemini_rate_limited:
        try:
            result = await consensus.evaluate(market)
            engine_used = "gemini"
        except Exception as exc:
            if "429" in str(exc) or "quota" in str(exc).lower():
                _gemini_rate_limited = True
            result = None

    if result is None:
        try:
            result = await stat_engine.evaluate(market)
        except Exception as exc:
            return BetRecord(
                ticker=market.ticker, title=market.title[:55],
                side="skip", price_cents=0, contracts=0, cost_cents=0,
                consensus=0.5, edge=0.0, agent_scores={},
                yes_bid=market.yes_bid, yes_ask=market.yes_ask,
                skipped=True, skip_reason=f"error: {exc}",
            )

    elapsed = time.perf_counter() - t0
    score = result.consensus_score
    action = result.action
    side = result.recommended_side

    implied = (market.yes_ask / 100.0) if side == "yes" else ((100 - market.yes_bid) / 100.0)
    p_win = score if side == "yes" else (1.0 - score)
    edge = p_win - implied

    skip_reason = ""
    if action == "skip":
        skip_reason = f"low_conviction({score:.3f})"
    elif edge < config.MIN_EDGE:
        skip_reason = f"edge={edge:+.3f}<{config.MIN_EDGE}"
    elif score < config.CONVICTION_THRESHOLD and (1 - score) < config.CONVICTION_THRESHOLD:
        skip_reason = f"score={score:.3f}<thresh"

    if skip_reason:
        return BetRecord(
            ticker=market.ticker, title=market.title[:55],
            side=side, price_cents=0, contracts=0, cost_cents=0,
            consensus=score, edge=edge,
            agent_scores=result.agent_scores,
            yes_bid=market.yes_bid, yes_ask=market.yes_ask,
            engine=engine_used,
            skipped=True, skip_reason=skip_reason,
        )

    sizing = portfolio.size_position(market, win_probability=p_win,
                                     side=side, balance_cents=balance_cents)
    if not sizing.valid:
        return BetRecord(
            ticker=market.ticker, title=market.title[:55],
            side=side, price_cents=sizing.price_cents, contracts=0, cost_cents=0,
            consensus=score, edge=edge,
            agent_scores=result.agent_scores,
            yes_bid=market.yes_bid, yes_ask=market.yes_ask,
            engine=engine_used,
            skipped=True, skip_reason=f"kelly: {sizing.reason}",
        )

    return BetRecord(
        ticker=market.ticker, title=market.title[:55],
        side=side, price_cents=sizing.price_cents,
        contracts=sizing.contracts, cost_cents=sizing.estimated_cost,
        consensus=score, edge=edge,
        agent_scores=result.agent_scores,
        yes_bid=market.yes_bid, yes_ask=market.yes_ask,
        engine=engine_used,
    )


# ── Pretty output ──────────────────────────────────────────────────────────────

def _print_header(mode: str):
    print()
    print(bold("=" * 84))
    print(bold(f"  KalshiBot v2  |  Paper Performance Test  |  {datetime.now().strftime('%Y-%m-%d %H:%M')}"))
    print(bold(f"  Mode: {mode}"))
    print(bold(f"  Claude: DISABLED  |  Gemini: {'enabled' if config.GOOGLE_API_KEY else 'no key'}  |  Statistical fallback: ON"))
    print(bold("=" * 84))
    print()


def _print_record(rec: BetRecord, idx: int, total: int):
    prefix = f"[{idx:>3}/{total}]"
    t = rec.ticker[:22]
    eng = dim(f"[{rec.engine}]") if rec.engine == "stat" else cyan(f"[{rec.engine}]")

    if rec.skipped:
        bar = _bar(rec.consensus, 10)
        print(f"  {dim(prefix)} {dim(t):<23} {dim('SKIP')}  {dim(rec.skip_reason):<30}"
              f"  {dim(f'score={rec.consensus:.2f}')}")
    else:
        side_col = green("YES") if rec.side == "yes" else red("NO ")
        edge_col = (green if rec.edge >= 0.20 else yellow)(f"+{rec.edge:.3f}")
        bar = _bar(rec.consensus, 12)
        bar_col = (green if rec.consensus >= 0.85 else yellow)(f"[{bar}]")
        cost = cyan(f"${rec.cost_cents/100:.2f}")
        print(
            f"  {prefix} {t:<23} BET {side_col}  "
            f"score={bar_col}{rec.consensus:.3f}  "
            f"edge={edge_col}  "
            f"{bold(str(rec.contracts))}x@{rec.price_cents}¢  cost={cost}  {eng}"
        )


def _print_agent_table(bets: list[BetRecord]):
    if not bets:
        return
    print()
    print(bold("  Agent Score Breakdown (bets only):"))
    hdr = f"  {'Ticker':<25} {'Forecast':>9} {'Sentiment':>9} {'Risk':>6} {'Arb':>6} {'Secondary':>9} │ {'Consensus':>9} {'Edge':>7} {'Side':>5}"
    print(hdr)
    print(f"  {'-'*25} {'-'*9} {'-'*9} {'-'*6} {'-'*6} {'-'*9} {'│':1} {'-'*9} {'-'*7} {'-'*5}")
    for rec in bets:
        s = rec.agent_scores
        edge_col = (green if rec.edge >= 0.20 else yellow)(f"+{rec.edge:.3f}")
        side_col = green("YES") if rec.side == "yes" else red("NO ")
        print(
            f"  {rec.ticker[:25]:<25} "
            f"{s.get('forecasting',0):>9.3f} "
            f"{s.get('sentiment',0):>9.3f} "
            f"{s.get('risk',0):>6.3f} "
            f"{s.get('arbitrage',0):>6.3f} "
            f"{s.get('secondary',0):>9.3f} │ "
            f"{rec.consensus:>9.3f} "
            f"{edge_col!s:>7}  "
            f"{side_col}"
        )


def _print_summary(summary: PerfSummary, balance_cents: int, elapsed: float,
                   prefiltered_out: int = 0):
    bets  = [b for b in summary.bets if not b.skipped]
    skips = [b for b in summary.bets if b.skipped]

    print()
    print(bold("=" * 84))
    print(bold("  PERFORMANCE SUMMARY"))
    print(bold("=" * 84))

    print(f"\n  {'Markets fetched / generated:':<34} {bold(summary.total_evaluated + prefiltered_out + len(skips))}")
    print(f"  {'Pre-filtered out:':<34} {dim(prefiltered_out)} (spread/price/liquidity)")
    print(f"  {'Markets analyzed by AI:':<34} {bold(summary.total_evaluated)}")
    print(f"  {'Bets placed (paper):':<34} {green(bold(len(bets)))}")
    print(f"  {'Skipped (low edge/score):':<34} {dim(len(skips))}")
    bet_rate = len(bets) / max(1, summary.total_evaluated) * 100
    rate_col = (green if bet_rate >= 10 else yellow)(f"{bet_rate:.1f}%")
    print(f"  {'Bet rate:':<34} {rate_col}")

    if bets:
        total_cost = sum(b.cost_cents for b in bets)
        avg_edge   = sum(b.edge for b in bets) / len(bets)
        avg_score  = sum(b.consensus for b in bets) / len(bets)
        avg_price  = sum(b.price_cents for b in bets) / len(bets)
        total_contracts = sum(b.contracts for b in bets)
        yes_bets = [b for b in bets if b.side == "yes"]
        no_bets  = [b for b in bets if b.side == "no"]
        ev_total = sum(b.edge * b.cost_cents for b in bets)

        print(f"\n  {bold('── Capital & Position ──────────────────────────────────────────')}")
        print(f"  {'Starting balance:':<34} {bold(f'${balance_cents/100:.2f}')}")
        print(f"  {'Total capital deployed:':<34} {cyan(bold(f'${total_cost/100:.2f}'))}")
        print(f"  {'% of balance deployed:':<34} {yellow(f'{total_cost/balance_cents*100:.2f}%')}")
        print(f"  {'Total contracts:':<34} {bold(total_contracts)}")
        print(f"  {'YES bets / NO bets:':<34} {green(len(yes_bets))} / {red(len(no_bets))}")

        print(f"\n  {bold('── Edge & Conviction ───────────────────────────────────────────')}")
        print(f"  {'Avg consensus score:':<34} {bold(f'{avg_score:.4f}')}")
        print(f"  {'Avg edge:':<34} {green(bold(f'+{avg_edge:.4f}'))}")
        print(f"  {'Avg bet price:':<34} {bold(f'{avg_price:.1f}¢')}")
        max_edge_bet = max(bets, key=lambda b: b.edge)
        min_edge_bet = min(bets, key=lambda b: b.edge)
        print(f"  {'Best edge:':<34} {green(f'+{max_edge_bet.edge:.3f}')}  [{max_edge_bet.ticker}]")
        print(f"  {'Weakest edge (still bet):':<34} {yellow(f'+{min_edge_bet.edge:.3f}')}  [{min_edge_bet.ticker}]")

        print(f"\n  {bold('── Expected Value ──────────────────────────────────────────────')}")
        print(f"  {'Expected profit (if calibrated):':<34} {green(bold(f'${ev_total/100:.2f}'))}")
        print(f"  {'Expected ROI:':<34} {green(bold(f'{ev_total/max(1,total_cost)*100:.2f}%'))}")

        print(f"\n  {bold('── Edge Distribution ───────────────────────────────────────────')}")
        buckets = [
            ("0.10-0.20 (moderate)",  lambda e: 0.10 <= e < 0.20),
            ("0.20-0.30 (good)",      lambda e: 0.20 <= e < 0.30),
            ("0.30-0.40 (strong)",    lambda e: 0.30 <= e < 0.40),
            ("0.40+     (exceptional)", lambda e: e >= 0.40),
        ]
        for label, test in buckets:
            count = sum(1 for b in bets if test(b.edge))
            if count == 0:
                continue
            bar = _bar(count / len(bets), 18)
            col = green if "strong" in label or "exceptional" in label else yellow
            print(f"  {'  ' + label:<36} {col(bar)} {count}")

        print(f"\n  {bold('── Skip Reasons ────────────────────────────────────────────────')}")
        reasons: dict[str, int] = {}
        for s in skips:
            key = re.split(r"[=<(]", s.skip_reason)[0].strip()
            reasons[key] = reasons.get(key, 0) + 1
        for reason, count in sorted(reasons.items(), key=lambda x: -x[1]):
            print(f"  {'  ' + reason:<36} {dim(count)}")

        print(f"\n  {bold('── Engine Breakdown ────────────────────────────────────────────')}")
        eng_counts: dict[str, int] = {}
        for b in bets:
            eng_counts[b.engine] = eng_counts.get(b.engine, 0) + 1
        for eng, cnt in sorted(eng_counts.items(), key=lambda x: -x[1]):
            print(f"  {'  ' + eng:<36} {cnt} bets")

    else:
        print(f"\n  {yellow('No bets placed.')}")
        print(f"  All {len(skips)} markets skipped at MIN_EDGE={config.MIN_EDGE} "
              f"and CONVICTION_THRESHOLD={config.CONVICTION_THRESHOLD}")

    print(f"\n  {'Time elapsed:':<34} {bold(f'{elapsed:.1f}s')}")
    print(f"  {'Gemini model:':<34} {bold(config.GEMINI_MODEL)}")
    print(f"  {'Conviction threshold:':<34} {bold(config.CONVICTION_THRESHOLD)}")
    print(f"  {'Min edge:':<34} {bold(config.MIN_EDGE)}")
    print()
    print(bold("=" * 84))
    print()


# ── Main ──────────────────────────────────────────────────────────────────────

async def main(args):
    if args.conviction is not None:
        config.CONVICTION_THRESHOLD = args.conviction
    if args.min_edge is not None:
        config.MIN_EDGE = args.min_edge

    balance_cents = args.balance
    use_gemini = args.gemini and bool(config.GOOGLE_API_KEY)

    # ── Fetch live CoinGecko prices ────────────────────────────────────────────
    print(f"  {cyan('Fetching live crypto prices')} (CoinGecko)...", end="", flush=True)
    try:
        loop = asyncio.get_event_loop()
        prices = await loop.run_in_executor(None, _fetch_coingecko_prices)
        _LIVE_PRICES.update(prices)
        price_str = "  ".join(f"{k}=${v:,.0f}" for k, v in prices.items() if v)
        print(green(f" {price_str}"))
    except Exception as exc:
        print(yellow(f" failed ({exc}) — using dummy prices"))
        _LIVE_PRICES.update({"BTC": 84000, "ETH": 2000, "SOL": 130, "XRP": 0.52, "DOGE": 0.08})

    # ── Get markets ────────────────────────────────────────────────────────────
    if args.dummy:
        _print_header("DUMMY BENCHMARK (synthetic markets + real CoinGecko prices)")
        print(f"  {cyan('Building dummy markets')}...", end="", flush=True)
        raw_markets = build_dummy_markets()
        print(green(f" {len(raw_markets)} dummy markets created"))
        balance_api_str = "(paper account)"
    else:
        _print_header(f"REAL MARKETS  |  Engine: {'Gemini' if use_gemini else 'Statistical'}")
        print(f"  {cyan('Connecting to Kalshi API')} [{config.KALSHI_ENV}]...", end="", flush=True)
        client = KalshiClient()
        balance_api = await client.get_balance()
        print(green(f" connected  (balance: ${balance_api/100:.2f})"))
        balance_api_str = f"${balance_api/100:.2f}"

        print(f"  {cyan('Fetching markets')}...", end="", flush=True)
        all_m: dict[str, Market] = {}
        try:
            batch, _ = await client.get_markets(limit=500, status="open")
            for m in batch:
                all_m[m.ticker] = m
        except Exception:
            pass
        try:
            events, _ = await client.get_events(limit=100, status="open")
            for ev in events:
                et = ev.get("event_ticker", "")
                if not et:
                    continue
                try:
                    for m in await client.get_event_markets(et):
                        all_m[m.ticker] = m
                except Exception:
                    pass
        except Exception:
            pass
        for crypto_et in ("KXUPDOWN", "KXBTCD", "KXETHD", "KXBTC", "KXETH"):
            try:
                batch, _ = await client.get_markets(limit=50, status="open", event_ticker=crypto_et)
                for m in batch:
                    all_m[m.ticker] = m
            except Exception:
                pass
        await client.close()
        raw_markets = list(all_m.values())
        print(green(f" {len(raw_markets)} fetched"))

    # ── Pre-filter ─────────────────────────────────────────────────────────────
    filtered = prefilter(raw_markets)
    markets = filtered[:args.markets]
    pre_filtered_out = len(raw_markets) - len(filtered)
    print(f"  {cyan('Pre-filter')}: {len(raw_markets)} → {len(filtered)} passed → "
          f"using top {len(markets)} by open interest")

    if not markets:
        print(red("  No markets passed pre-filter."))
        return

    # ── Setup ──────────────────────────────────────────────────────────────────
    consensus = ConsensusEngine()
    stat_engine = StatisticalAgent()
    portfolio = PortfolioManager()
    summary = PerfSummary()

    engine_label = cyan(f"Gemini {config.GEMINI_MODEL}") if use_gemini else cyan("Statistical (calibrated Bayesian + log-normal)")
    print()
    print(f"  {bold('Evaluating markets...')}")
    print(f"  {'Engine:':<26} {engine_label}")
    print(f"  {'Concurrency:':<26} {args.concurrency}")
    print(f"  {'Paper balance:':<26} ${balance_cents/100:.2f}")
    print(f"  {'Conviction threshold:':<26} {bold(config.CONVICTION_THRESHOLD)}")
    print(f"  {'Min edge:':<26} {bold(config.MIN_EDGE)}")
    print()
    print(f"  {dim('─' * 80)}")

    # ── Evaluate ───────────────────────────────────────────────────────────────
    t_start = time.perf_counter()
    semaphore = asyncio.Semaphore(args.concurrency)

    async def _run(market: Market, idx: int) -> BetRecord:
        async with semaphore:
            rec = await evaluate_market(
                market, consensus, stat_engine, portfolio,
                balance_cents, use_gemini=use_gemini,
            )
            summary.total_evaluated += 1
            summary.bets.append(rec)
            _print_record(rec, idx, len(markets))
            return rec

    tasks = [_run(m, i + 1) for i, m in enumerate(markets)]
    await asyncio.gather(*tasks)
    elapsed = time.perf_counter() - t_start

    # ── Print results ──────────────────────────────────────────────────────────
    bets = [b for b in summary.bets if not b.skipped]
    if bets:
        _print_agent_table(bets)

    _print_summary(summary, balance_cents, elapsed, pre_filtered_out)


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    p = argparse.ArgumentParser(description="KalshiBot v2 paper performance test")
    p.add_argument("--markets",     type=int,   default=25,    help="# markets to analyze (default: 25)")
    p.add_argument("--balance",     type=int,   default=25000, help="Paper balance in cents (default: $250)")
    p.add_argument("--concurrency", type=int,   default=5,     help="Parallel evaluations (default: 5)")
    p.add_argument("--dummy",       action="store_true",       help="Use synthetic dummy markets")
    p.add_argument("--gemini",      action="store_true",       help="Use Gemini API (slow, rate-limited)")
    p.add_argument("--conviction",  type=float, default=None,  help="Override CONVICTION_THRESHOLD")
    p.add_argument("--min-edge",    type=float, default=None,  help="Override MIN_EDGE")
    args = p.parse_args()

    asyncio.run(main(args))
