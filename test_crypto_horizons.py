#!/usr/bin/env python3
"""
test_crypto_horizons.py — Live tradability test across all crypto time horizons.

Connects to the real Kalshi API (prod/demo per .env), fetches every crypto
market, and reports which ones the bot can trade across five time horizons:

  Tier 0 — 15-minute scalps   (UPDOWN markets, or closing within 4 h)
  Tier 1 — Hourly / Daily     (closing within 24 h)
  Tier 2 — Daily              (closing within 48 h)
  Tier 3 — Weekly / Monthly   (closing within 365 days)
  Tier X — Yearly / Long-term (beyond 365 days → outside bot horizon)

For each market the script shows:
  PASS — all filters satisfied, bot would evaluate this market
  SKIP — which filter killed it (price, spread, OI, horizon, etc.)

Usage:
  venv/bin/python test_crypto_horizons.py
  venv/bin/python test_crypto_horizons.py --show-all   # include non-crypto
  venv/bin/python test_crypto_horizons.py --brief       # summary table only
"""

import asyncio
import sys
import os
import argparse
from datetime import datetime, timezone
from pathlib import Path

# ── Path setup ────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import config
from kalshi_api import KalshiClient

# ── ANSI colours ─────────────────────────────────────────────────────────────
GRN  = "\033[92m"
YEL  = "\033[93m"
RED  = "\033[91m"
CYN  = "\033[96m"
BLD  = "\033[1m"
DIM  = "\033[2m"
RST  = "\033[0m"

W = 90  # table width


# ── Horizon buckets ───────────────────────────────────────────────────────────
HORIZONS = {
    0: ("15 min / Intraday (≤ 4 h)",   4   * 3600),
    1: ("Hourly / Daily   (≤ 24 h)",   24  * 3600),
    2: ("Daily / 2-Day    (≤ 48 h)",   48  * 3600),
    3: ("Weekly / Monthly (≤ 365 d)",  365 * 86400),
    4: ("Yearly / Long-term (> 365 d)", float("inf")),
}

CRYPTO_PREFIXES = ("KXBTC", "KXETH", "KXSOL", "KXXRP", "KXDOGE", "KXUPDOWN", "KXBTC15M", "KXETH15M", "KXSOL15M", "KXBTCD")
CRYPTO_KEYWORDS = ("BITCOIN", "ETHEREUM", "BTC/ETH", "SOLANA", "DOGECOIN", "XRP", "HOURLY")

MIN_MARKET_PRICE = config.MIN_MARKET_PRICE          # 8¢
MAX_MARKET_PRICE = config.MAX_MARKET_PRICE          # 88¢
MIN_OPEN_INTEREST = config.MIN_OPEN_INTEREST        # 100
MAX_SPREAD_CENTS  = config.MAX_SPREAD_CENTS         # 15
MAX_DAYS_TO_CLOSE = config.MAX_DAYS_TO_CLOSE        # 365
MIN_DAYS_TO_CLOSE = config.MIN_DAYS_TO_CLOSE        # 0


# ── Helpers ───────────────────────────────────────────────────────────────────

def secs_until_close(m) -> float | None:
    ct = getattr(m, "close_time", None)
    if not ct:
        return None
    try:
        dt = datetime.fromisoformat(str(ct).replace("Z", "+00:00"))
        return (dt - datetime.now(timezone.utc)).total_seconds()
    except Exception:
        return None


def is_updown(ticker: str) -> bool:
    t = (ticker or "").upper()
    if t.endswith("15M"):
        return True
    return "UPDOWN" in t and not t.startswith(("KXBTCD", "KXETHD"))


def is_crypto(m) -> bool:
    ticker = getattr(m, "ticker", "").upper()
    title  = getattr(m, "title",  "").upper()
    if any(ticker.startswith(p) for p in CRYPTO_PREFIXES):
        return True
    if ticker.endswith("15M") or (ticker.endswith("D") and any(c in ticker for c in ("BTC", "ETH", "SOL", "XRP", "DOGE"))):
        return True
    if any(k in title for k in CRYPTO_KEYWORDS):
        return True
    if any(c in ticker for c in ("BTC", "ETH", "SOL")):
        return True
    return False


def is_hourly(ticker: str) -> bool:
    t = (ticker or "").upper()
    return t.startswith(("KXBTCD", "KXETHD")) or (t.endswith("D") and any(c in t for c in ("BTC", "ETH", "SOL", "XRP", "DOGE", "KXBTC", "KXETH")))


def get_tier(m) -> int:
    secs = secs_until_close(m)
    if is_updown(m.ticker):
        return 0
    if is_hourly(m.ticker):
        return 1
    if secs is not None and 0 < secs <= 4 * 3600:
        return 0
    if secs is not None and 0 < secs <= 24 * 3600:
        return 1
    if secs is not None and 0 < secs <= 48 * 3600:
        return 2
    if secs is None or secs > MAX_DAYS_TO_CLOSE * 86400:
        return 4
    return 3


def filter_reason(m) -> str:
    """Return '' if the market passes all bot filters, or a rejection reason."""
    secs = secs_until_close(m)

    # ── Horizon ──────────────────────────────────────────────────────────────
    if secs is None:
        return "no close_time"
    if secs <= 0:
        return "already closed"
    days = secs / 86400
    if days > MAX_DAYS_TO_CLOSE:
        return f"horizon {days:.0f}d > max {MAX_DAYS_TO_CLOSE}d"
    if MIN_DAYS_TO_CLOSE > 0 and days < MIN_DAYS_TO_CLOSE:
        return f"horizon {days:.2f}d < min {MIN_DAYS_TO_CLOSE}d"

    # Freshness: only exclude if < 2 min (2–30 min are primary 15-min targets)
    if is_updown(m.ticker) and secs < 120:
        return f"<2 min left ({secs:.0f}s)"

    # ── Price window ─────────────────────────────────────────────────────────
    yes_bid = getattr(m, "yes_bid", 0) or 0
    yes_ask = getattr(m, "yes_ask", 0) or 0

    if yes_bid > 0 and not (MIN_MARKET_PRICE <= yes_bid <= MAX_MARKET_PRICE):
        return f"yes_bid {yes_bid}¢ outside [{MIN_MARKET_PRICE}, {MAX_MARKET_PRICE}]"
    if yes_ask > 0 and not (MIN_MARKET_PRICE <= yes_ask <= MAX_MARKET_PRICE):
        return f"yes_ask {yes_ask}¢ outside [{MIN_MARKET_PRICE}, {MAX_MARKET_PRICE}]"

    # ── Spread ────────────────────────────────────────────────────────────────
    if yes_bid > 0 and yes_ask > 0:
        spread = yes_ask - yes_bid
        if spread > MAX_SPREAD_CENTS:
            return f"spread {spread}¢ > max {MAX_SPREAD_CENTS}¢"

    # ── Open Interest ─────────────────────────────────────────────────────────
    oi = getattr(m, "open_interest", 0) or 0
    is_fast = ("UPDOWN" in m.ticker.upper() or m.ticker.upper().endswith("15M")
               or m.ticker.upper().startswith(("KXBTCD", "KXETHD")))
    oi_min  = 10 if is_fast else MIN_OPEN_INTEREST
    if oi < oi_min:
        return f"OI {oi} < min {oi_min}"

    # ── Status ────────────────────────────────────────────────────────────────
    status = (getattr(m, "status", "") or "").lower()
    if status and status not in ("active", "open", ""):
        return f"status={status}"

    return ""   # PASS


def fmt_close(m) -> str:
    ct = getattr(m, "close_time", None)
    if not ct:
        return "no close time"
    try:
        dt = datetime.fromisoformat(str(ct).replace("Z", "+00:00"))
        secs = (dt - datetime.now(timezone.utc)).total_seconds()
        if secs < 3600:
            return f"{int(secs // 60)}m"
        if secs < 86400:
            return f"{secs/3600:.1f}h"
        return f"{secs/86400:.1f}d  ({dt.strftime('%b %d %H:%M')} UTC)"
    except Exception:
        return str(ct)[:16]


def fmt_price(m) -> str:
    bid = getattr(m, "yes_bid", None)
    ask = getattr(m, "yes_ask", None)
    if bid and ask:
        return f"{bid}¢/{ask}¢"
    if bid:
        return f"{bid}¢ bid"
    if ask:
        return f"{ask}¢ ask"
    return "—"


# ── Market fetching (mirrors bot._fetch_markets) ──────────────────────────────

async def fetch_all_crypto_markets(client: KalshiClient) -> list:
    """
    Replicate the bot's two-pass market discovery:
      Pass 1 — broad paginated scan (up to 2000 markets)
      Pass 2 — targeted crypto event discovery
    """
    print(f"\n{DIM}  Fetching markets (pass 1 — broad scan)…{RST}")
    markets = []
    cursor = ""
    for page in range(2):
        try:
            batch, cursor = await client.get_markets(limit=1000, status="open", cursor=cursor)
        except Exception as exc:
            print(f"  {RED}get_markets failed: {exc}{RST}")
            break
        if not batch:
            break
        markets.extend(batch)
        print(f"    page {page+1}: {len(batch)} markets (total {len(markets)})")
        if not cursor:
            break

    print(f"{DIM}  Fetching markets (pass 2 — targeted crypto event scan)…{RST}")
    all_events = []
    cursor = ""
    for _ in range(15):
        try:
            ev_batch, cursor = await client.get_events(limit=200, status="open", cursor=cursor)
        except Exception as exc:
            print(f"  {YEL}get_events failed: {exc}{RST}")
            break
        if not ev_batch:
            break
        all_events.extend(ev_batch)
        if not cursor:
            break

    # Filter events to crypto (15M suffix, D suffix, product keywords, HOURLY)
    _PREFIXES = ("KXBTC", "KXETH", "KXSOL", "KXXRP", "KXDOGE", "KXUPDOWN", "KXBTC15M", "KXETH15M", "KXSOL15M", "KXBTCD")
    _KWS = ["BITCOIN", "ETHEREUM", "SOLANA", "DOGECOIN", "XRP", "BTC", "ETH", "SOL", "UPDOWN", "HOURLY"]
    crypto_event_tickers = []
    for e in all_events:
        title  = e.get("title", "").upper()
        ticker = (e.get("event_ticker") or "").upper()
        words  = title.replace("/", " ").replace("-", " ").split()
        is_crypto_ev = any(p in ticker for p in _PREFIXES) or any(kw in words for kw in _KWS)
        if not is_crypto_ev and ticker:
            if ticker.endswith("15M") or (ticker.endswith("D") and any(c in ticker for c in ("BTC", "ETH", "SOL", "XRP", "DOGE"))):
                is_crypto_ev = True
        if is_crypto_ev:
            crypto_event_tickers.append(e.get("event_ticker", ""))

    def _prio(t):
        u = (t or "").upper()
        if u.endswith("15M") or "UPDOWN" in u:
            return (0, u)
        if u.endswith("D") or "KXBTCD" in u or "KXETHD" in u:
            return (1, u)
        return (2, u)
    crypto_event_tickers.sort(key=_prio)
    print(f"  Found {len(crypto_event_tickers)} crypto events in {len(all_events)} total events")

    unique = {m.ticker: m for m in markets}
    for et in crypto_event_tickers[:50]:
        try:
            batch = await client.get_event_markets_all(et)
            for m in batch:
                unique[m.ticker] = m
        except Exception:
            pass

    # Proactive fallback: 15m + hourly product patterns
    if not any(is_updown(t) for t in unique) or not any(is_hourly(t) for t in unique):
        for try_ticker in ("KXUPDOWN", "KXUPDOWN-26", "KXUPDOWN-27", "KXBTC15M", "KXETH15M", "KXSOL15M", "KXBTCD", "KXETHD"):
            try:
                batch = await client.get_event_markets_all(try_ticker)
                for m in batch:
                    unique[m.ticker] = m
                if batch:
                    pass
            except Exception:
                pass

    return list(unique.values())


# ── Report ────────────────────────────────────────────────────────────────────

def print_report(all_markets: list, brief: bool, show_all: bool):
    # Split: crypto vs non-crypto
    crypto  = [m for m in all_markets if is_crypto(m)]
    other   = [m for m in all_markets if not is_crypto(m)]

    print(f"\n{'═' * W}")
    print(f"  {BLD}KalshiBot v2 — Crypto Horizon Tradability Report{RST}")
    print(f"  Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print(f"  Total markets fetched   : {len(all_markets)}")
    print(f"  Crypto markets found    : {len(crypto)}")
    print(f"  Non-crypto markets      : {len(other)}")
    print(f"{'═' * W}")

    # ── Bucket crypto by tier ─────────────────────────────────────────────────
    buckets: dict[int, list] = {0: [], 1: [], 2: [], 3: [], 4: []}
    for m in crypto:
        buckets[get_tier(m)].append(m)

    tier_labels = {
        0: ("15-min / Intraday (≤ 4 h)",     "KXUPDOWN-* / any closing < 4h"),
        1: ("Hourly / Daily   (≤ 24 h)",      "KXBTCD-*, KXETHD-* (daily bars)"),
        2: ("Daily / 2-Day    (≤ 48 h)",      "KXBTC-*, KXETH-* range markets"),
        3: ("Weekly / Monthly (≤ 365 d)",     "KXBTCMAX-*, monthly/annual"),
        4: ("Yearly / Long-term (> 365 d)",   "Beyond bot horizon — never traded"),
    }

    TIER_COLORS = {0: CYN, 1: GRN, 2: YEL, 3: YEL, 4: DIM}

    for tier in range(5):
        markets = buckets[tier]
        label, example = tier_labels[tier]
        tc = TIER_COLORS[tier]
        print(f"\n{tc}{BLD}  Tier {tier} — {label}{RST}")
        print(f"  {DIM}Examples: {example}{RST}")
        print(f"  Markets: {len(markets)}  ", end="")

        passing  = [m for m in markets if not filter_reason(m)]
        skipped  = [m for m in markets if filter_reason(m)]
        print(f"{GRN}PASS: {len(passing)}{RST}  {RED}SKIP: {len(skipped)}{RST}")
        print(f"  {'─' * (W - 4)}")

        if brief:
            # Just show a compact one-liner per market
            for m in sorted(markets, key=lambda x: x.close_time or ""):
                reason = filter_reason(m)
                status = f"{GRN}PASS{RST}" if not reason else f"{RED}SKIP ({reason}){RST}"
                title  = (getattr(m, "title", "") or m.ticker)[:52]
                closes = fmt_close(m)
                price  = fmt_price(m)
                print(f"  {status:<40}  {m.ticker:<28}  {price:<12}  closes {closes}")
        else:
            # Full table
            col = f"{'TICKER':<28}  {'TITLE':<38}  {'PRICE':<12}  {'CLOSES':<14}  {'OI':>6}  RESULT"
            print(f"  {DIM}{col}{RST}")
            print(f"  {'─' * (W - 4)}")
            for m in sorted(markets, key=lambda x: x.close_time or ""):
                reason = filter_reason(m)
                result = f"{GRN}✅ PASS{RST}" if not reason else f"{RED}✗ {reason}{RST}"
                title  = (getattr(m, "title", "") or "")[:38]
                ticker = m.ticker[:28]
                price  = fmt_price(m)
                closes = fmt_close(m)
                oi     = getattr(m, "open_interest", 0) or 0
                print(f"  {ticker:<28}  {title:<38}  {price:<12}  {closes:<14}  {oi:>6}  {result}")

        if not markets:
            print(f"  {DIM}No crypto markets in this tier right now.{RST}")

    # ── Summary table ─────────────────────────────────────────────────────────
    print(f"\n{'═' * W}")
    print(f"  {BLD}SUMMARY — Can KalshiBot trade each horizon?{RST}")
    print(f"  {'─' * (W - 4)}")
    print(f"  {'TIER':<6}  {'TIME HORIZON':<32}  {'TOTAL':>7}  {'PASS':>7}  {'SKIP':>7}  {'TRADEABLE?'}")
    print(f"  {'─' * (W - 4)}")

    for tier in range(5):
        markets  = buckets[tier]
        passing  = [m for m in markets if not filter_reason(m)]
        skipped  = [m for m in markets if filter_reason(m)]
        label, _ = tier_labels[tier]
        if tier == 4:
            verdict = f"{DIM}NOT IN SCOPE — beyond MAX_DAYS_TO_CLOSE={MAX_DAYS_TO_CLOSE}d{RST}"
        elif not markets:
            verdict = f"{YEL}⚠  No markets available right now{RST}"
        elif passing:
            verdict = f"{GRN}✅ YES — {len(passing)} tradeable market(s){RST}"
        else:
            verdict = f"{RED}✗  No markets pass the current filters{RST}"
        print(f"  {tier:<6}  {label:<32}  {len(markets):>7}  {len(passing):>7}  {len(skipped):>7}  {verdict}")

    print(f"  {'─' * (W - 4)}")
    print(f"\n  {DIM}Filter settings used:{RST}")
    print(f"  {DIM}  Price window : {MIN_MARKET_PRICE}¢ – {MAX_MARKET_PRICE}¢{RST}")
    print(f"  {DIM}  Max spread   : {MAX_SPREAD_CENTS}¢{RST}")
    print(f"  {DIM}  Min OI       : {MIN_OPEN_INTEREST} contracts  (10 for UPDOWN/daily){RST}")
    print(f"  {DIM}  Max horizon  : {MAX_DAYS_TO_CLOSE} days (≈ {MAX_DAYS_TO_CLOSE//30} months){RST}")
    print(f"  {DIM}  KALSHI_ENV   : {config.KALSHI_ENV}{RST}")
    print(f"{'═' * W}\n")

    # ── Skip reason breakdown ─────────────────────────────────────────────────
    all_skipped = [m for m in crypto if filter_reason(m)]
    if all_skipped:
        reason_counts: dict[str, int] = {}
        for m in all_skipped:
            r = filter_reason(m)
            # Normalise reason to a category
            if "OI" in r:           cat = "Open Interest too low"
            elif "bid" in r:        cat = "Price out of window (bid)"
            elif "ask" in r:        cat = "Price out of window (ask)"
            elif "spread" in r:     cat = "Spread too wide"
            elif "horizon" in r:    cat = "Outside time horizon"
            elif "closed" in r:     cat = "Already closed"
            elif "no close" in r:   cat = "No close_time"
            elif "status" in r:     cat = "Non-active status"
            else:                   cat = r
            reason_counts[cat] = reason_counts.get(cat, 0) + 1
        print(f"  {BLD}Skip reason breakdown (crypto){RST}")
        for cat, count in sorted(reason_counts.items(), key=lambda x: -x[1]):
            bar = "█" * min(count, 40)
            print(f"  {cat:<40}  {count:>4}  {YEL}{bar}{RST}")
        print()


# ── Entry point ───────────────────────────────────────────────────────────────

async def main():
    parser = argparse.ArgumentParser(description="Test bot tradability across crypto time horizons")
    parser.add_argument("--show-all", action="store_true", help="Also list non-crypto markets")
    parser.add_argument("--brief",    action="store_true", help="Compact one-liner per market")
    args = parser.parse_args()

    print(f"\n{'═' * W}")
    print(f"  {BLD}KalshiBot v2 — Crypto Horizon Tradability Test{RST}")
    print(f"  Env: {BLD}{config.KALSHI_ENV.upper()}{RST}  |  Base URL: {config.KALSHI_BASE_URL}")
    print(f"{'═' * W}")

    # Validate config
    issues = config.validate_config()
    for issue in issues:
        print(f"  {YEL}⚠  Config: {issue}{RST}")

    client = KalshiClient()
    try:
        all_markets = await fetch_all_crypto_markets(client)
    finally:
        await client.close()

    if not all_markets:
        print(f"\n{RED}  No markets fetched. Check API credentials and network.{RST}\n")
        sys.exit(1)

    print_report(all_markets, brief=args.brief, show_all=args.show_all)


if __name__ == "__main__":
    asyncio.run(main())
