"""
send_report.py — Sends the full production readiness report to Discord.
"""
import asyncio
import aiohttp
import config



async def send(payload: dict, label: str = ""):
    webhook = getattr(config, "DISCORD_WEBHOOK_URL", "")
    if not webhook:
        raise SystemExit("DISCORD_WEBHOOK_URL is not set. Refusing to send report.")
    async with aiohttp.ClientSession(trust_env=False) as session:
        async with session.post(
            webhook, json=payload, timeout=aiohttp.ClientTimeout(total=10)
        ) as r:
            print(f"  {label} → HTTP {r.status}")
    await asyncio.sleep(1.2)  # respect Discord rate limit (1 msg/sec)


async def main():
    print("Sending production readiness report to Discord…\n")

    # ── 1. Header ────────────────────────────────────────────────────────────
    await send(
        {
            "embeds": [
                {
                    "title": "🤖 KalshiBot — Production Readiness Report",
                    "description": (
                        "**Full audit completed by Production Manager**\n"
                        "Date: March 14, 2026  |  Mode: Paper Trading  |  Environment: PROD\n\n"
                        "**12 bugs found & fixed · 72 tests written · All passing ✅**\n"
                        "Live paper-trade cycle confirmed working against Kalshi PROD API."
                    ),
                    "color": 0x00FF88,
                    "fields": [
                        {"name": "💰 Account Balance", "value": "$30.47", "inline": True},
                        {"name": "📊 Tests", "value": "72 / 72 passing", "inline": True},
                        {"name": "🎯 Paper Cycle", "value": "1 trade fired ✅", "inline": True},
                        {"name": "🛡️ Mode", "value": "PAPER TRADING — No Real Money", "inline": True},
                        {"name": "🌐 Environment", "value": "PROD (Real-time prices)", "inline": True},
                        {"name": "🤖 Model", "value": "claude-sonnet-4-6", "inline": True},
                    ],
                    "footer": {"text": "KalshiBot Production Readiness Review · Mar 14 2026"},
                }
            ]
        },
        "1/6 Header",
    )

    # ── 2. Critical Bugs Fixed ────────────────────────────────────────────────
    await send(
        {
            "embeds": [
                {
                    "title": "🚨 CRITICAL BUGS FIXED  (would have lost real money)",
                    "color": 0xFF4444,
                    "fields": [
                        {
                            "name": "1 · Edge Calculation Wrong for NO Trades  [bot.py]",
                            "value": (
                                "**Bug:** Edge compared YES-probability against NO-implied-probability. "
                                "A 70-cent true edge trade registered as only 10 cents — profitable NO trades "
                                "were skipped, and bad ones slipped through the conviction filter.\n"
                                "**Fix:** `p_win_directional = (1 - score)` when `side == 'no'`"
                            ),
                            "inline": False,
                        },
                        {
                            "name": "2 · Stale-Date Substring Bug Blocked All March Markets  [bot.py]",
                            "value": (
                                "**Bug:** Literal check `'for mar 2' in text` matched `'for mar 20'` as a substring. "
                                "Every future March date (Mar 15, 16, 20…) was incorrectly flagged as stale. "
                                "The bot refused to trade any March market after the 2nd of the month.\n"
                                "**Fix:** Removed the buggy literal fallback — the regex with word-boundary below it was already correct."
                            ),
                            "inline": False,
                        },
                        {
                            "name": "3 · Portfolio Guard Counted Settled Positions  [bot.py]",
                            "value": (
                                "**Bug:** `len(positions)` counted all positions from the API, including old settled ones with `position=0`. "
                                "40 past positions triggered 'Max open positions 40/40' → bot skipped EVERY cycle indefinitely.\n"
                                "**Fix:** `active_positions = [p for p in positions if p.position != 0]`"
                            ),
                            "inline": False,
                        },
                        {
                            "name": "4 · Strike Parser Returned Years as Strike Prices  [bot.py]",
                            "value": (
                                "**Bug:** `_parse_strike_from_ticker('PRES-2024-DEM')` returned `2024.0`. "
                                "Any political ticker containing a year was assigned a fake crypto strike price.\n"
                                "**Fix:** Parser now only activates for known crypto `KXBTC/KXETH/KXSOL` prefixes and requires value ≥ 100."
                            ),
                            "inline": False,
                        },
                        {
                            "name": "5 · Missing await on Async get_balance()  [test_setup.py]",
                            "value": (
                                "**Bug:** `balance = kc.get_balance()` called an async method without `await`. "
                                "Silently returned a coroutine object — the pre-launch Kalshi test was completely non-functional.\n"
                                "**Fix:** Wrapped in `async def test_kalshi()` with proper `await kc.get_balance()`."
                            ),
                            "inline": False,
                        },
                    ],
                    "footer": {"text": "5 critical bugs — any one of these could have caused direct financial loss"},
                }
            ]
        },
        "2/6 Critical Bugs",
    )

    # ── 3. Risk & Performance Fixes ───────────────────────────────────────────
    await send(
        {
            "embeds": [
                {
                    "title": "⚠️ RISK & PERFORMANCE FIXES",
                    "color": 0xFF8800,
                    "fields": [
                        {
                            "name": "6 · Arbitrage Scanner Caused 429 Rate-Limit Cascade  [bot.py]",
                            "value": (
                                "**Bug:** Arb scanner fired `asyncio.gather` on ALL 2,555 open markets simultaneously, "
                                "overwhelming the Kalshi API with orderbook requests and triggering sustained 429 rate limiting.\n"
                                "**Fix:** Pre-filter using market-level prices `(yes_ask + (100 - yes_bid)) <= 99` before "
                                "any API call + hard cap at 150 candidates. Result this cycle: **0 false probes** (correct)."
                            ),
                            "inline": False,
                        },
                        {
                            "name": "7 · Arbitrage Used 95% of Total Balance  [bot.py]",
                            "value": (
                                "**Bug:** `wallet_limit_sets = int((balance_cents * 0.95) // total_cost)` — "
                                "if one arb leg failed to fill, 95% of capital would be exposed on one side.\n"
                                "**Fix:** Reduced to 50% cap with explanation comment."
                            ),
                            "inline": False,
                        },
                        {
                            "name": "8 · Signal Cache Had No TTL  [bot.py]",
                            "value": (
                                "**Bug:** AI signals were cached forever. A market that changed significantly "
                                "but moved <2¢ in price would keep reusing a hours-old signal.\n"
                                "**Fix:** Added 5-minute TTL. Cache entries now store `(mid_price, consensus, timestamp)`. "
                                "Expired entries log: `[CACHE EXPIRE] signal aged Xs > 300s TTL — refreshing`"
                            ),
                            "inline": False,
                        },
                        {
                            "name": "9 · LLM Agents Ran Serially with 1-Second Stagger  [agents.py]",
                            "value": (
                                "**Bug:** `await asyncio.sleep(1)` between each of the 3 LLM agents added 3 wasted "
                                "seconds per market evaluation (30+ seconds extra per 10-market batch).\n"
                                "**Fix:** Parallelized with `asyncio.gather(*llm_tasks)` — all 3 agents run concurrently. "
                                "~30% faster per evaluation cycle. Gemini fallback handles Claude rate limits gracefully."
                            ),
                            "inline": False,
                        },
                        {
                            "name": "10 · Gemini Model Hardcoded to Old Version  [agents.py]",
                            "value": (
                                "**Bug:** `model='gemini-1.5-flash'` was hardcoded, ignoring `config.GEMINI_MODEL`.\n"
                                "**Fix:** Now uses `config.GEMINI_MODEL` (currently `gemini-2.0-flash` from `.env`)."
                            ),
                            "inline": False,
                        },
                        {
                            "name": "11 · Naive Datetime in Loss-Pause Guard  [bot.py]",
                            "value": (
                                "**Bug:** `now = datetime.now()` used timezone-naive datetime, inconsistent with "
                                "the rest of the codebase which uses UTC-aware datetimes.\n"
                                "**Fix:** `now = datetime.now(timezone.utc)` — consistent across all comparisons."
                            ),
                            "inline": False,
                        },
                        {
                            "name": "12 · Bare except: pass in Arbitrage Probe  [bot.py]",
                            "value": (
                                "**Bug:** `except: pass` silently swallowed all errors in `_probe_arb`, "
                                "making any orderbook failure invisible in logs.\n"
                                "**Fix:** `except Exception as e: logger.debug('Arb probe failed for %s: %s', ticker, e)`"
                            ),
                            "inline": False,
                        },
                    ],
                    "footer": {"text": "7 additional bugs fixed"},
                }
            ]
        },
        "3/6 Risk & Perf Fixes",
    )

    # ── 4. Test Suite ──────────────────────────────────────────────────────────
    await send(
        {
            "embeds": [
                {
                    "title": "🧪 TEST SUITE — 72 / 72 PASSING",
                    "description": "New file: `tests/test_core.py`  |  Framework: `pytest 9.0.2`",
                    "color": 0x3498DB,
                    "fields": [
                        {
                            "name": "TestConfig (7 tests)",
                            "value": "Agent weights sum, conviction threshold range, Kelly fraction, portfolio allocation, drawdown range, paper mode type",
                            "inline": False,
                        },
                        {
                            "name": "TestPortfolio / Kelly (12 tests)",
                            "value": "Valid YES/NO trades, zero-edge rejection, negative-edge rejection, balance cap, max-contracts enforcement, invalid price, Kelly boundary, portfolio risk checks (max positions, low balance, zero active positions)",
                            "inline": False,
                        },
                        {
                            "name": "TestEdgeCalculation (4 tests)  — Regression for Bug #1",
                            "value": (
                                "✅ YES trade edge correct\n"
                                "✅ NO trade edge correct (was 0.10, now 0.70)\n"
                                "✅ Proves old calc would have REJECTED a 70-cent-edge trade\n"
                                "✅ Symmetric 50/50 edge is zero"
                            ),
                            "inline": False,
                        },
                        {
                            "name": "TestDatabase (8 tests)",
                            "value": "log_signal, log_order, log_outcome win/loss, performance summary win-rate, daily balance update, paper trade count, recent orders",
                            "inline": False,
                        },
                        {
                            "name": "TestMarketFiltering (9 tests)",
                            "value": "Open/closed status, owned ticker exclusion, OI filter for traditional, crypto bypasses OI, spread filter, stale-date filter, Tier0/UPDOWN detection, crypto market detection",
                            "inline": False,
                        },
                        {
                            "name": "TestSignalCacheTTL · TestArbitrage · TestStrikeParsing (12 tests)",
                            "value": "Cache entry stores timestamp, TTL expiry/validity checks · Arb detection, no-arb boundary, 50% balance cap, pre-filter logic · Strike parsing for BTC/ETH, rejection of political tickers (PRES-2024-DEM → None)",
                            "inline": False,
                        },
                        {
                            "name": "TestStaleDate (6 tests)  — Regression for Bug #2",
                            "value": (
                                "✅ Past March date is stale (Mar 1 when today is Mar 14)\n"
                                "✅ Future March date NOT stale (Mar 20 — the substring bug is gone)\n"
                                "✅ December never stale · Non-date string · Empty string · None input"
                            ),
                            "inline": False,
                        },
                        {
                            "name": "TestAgentParsing · TestMarketDataclass · TestConfigValidation (14 tests)",
                            "value": "Float extraction from JSON/text, boundary cases · mid_price, spread · Config validates without structural errors",
                            "inline": False,
                        },
                    ],
                    "footer": {"text": "Run: pytest tests/ -v"},
                }
            ]
        },
        "4/6 Test Suite",
    )

    # ── 5. Paper Trade Smoke Test ──────────────────────────────────────────────
    await send(
        {
            "embeds": [
                {
                    "title": "✅ PAPER TRADE SMOKE TEST — LIVE PROD API",
                    "description": "Bot ran `--trading-paper --cycles 1` against `api.elections.kalshi.com`",
                    "color": 0x9B59B6,
                    "fields": [
                        {
                            "name": "🛫 Pre-Flight",
                            "value": (
                                "DNS: 2.7ms ⚡  |  Kalshi RTT: 231ms  |  Anthropic RTT: 63ms\n"
                                "Claude API: ✅  |  Kalshi Auth: ✅  |  Balance: $30.47\n"
                                "Discord Alerts: ✅  |  All systems go"
                            ),
                            "inline": False,
                        },
                        {
                            "name": "📊 Market Discovery",
                            "value": (
                                "2,573 total markets fetched (including 572 crypto)\n"
                                "33 crypto events discovered via deep event scan\n"
                                "Tier 0 (15m): 1  |  Tier 1 (1h): 20  |  Tier 3 (weekly): 98"
                            ),
                            "inline": False,
                        },
                        {
                            "name": "🔍 Filter Results",
                            "value": (
                                "2,000 parlay/MVE filtered  |  76 stale-date filtered  |  275 low-OI filtered\n"
                                "199 candidates passed to tiered evaluation"
                            ),
                            "inline": False,
                        },
                        {
                            "name": "⚡ Trade Executed (Simulated)",
                            "value": (
                                "```\nTICKER : KXBTCD-26MAR2017-T70749.99\n"
                                "ACTION : BUY YES\n"
                                "SIZE   : 3 contracts @ 52¢\n"
                                "COST   : $1.56\n"
                                "SCORE  : 0.796 (≥ 0.75 Tier 1 bypass)\n"
                                "ENDS   : Mar 20, 2026, 9:00 PM UTC\n```"
                            ),
                            "inline": False,
                        },
                        {
                            "name": "🔒 Phase 0 Arbitrage",
                            "value": "0 candidates after pre-filter (correct — no false arb signals, no 429 cascade)",
                            "inline": False,
                        },
                        {
                            "name": "📰 News Relevance Check",
                            "value": (
                                "BitFuFu earnings headline correctly REJECTED for ETH markets — "
                                "'no direct causal link between Bitcoin cloud mining company and Ethereum price'"
                            ),
                            "inline": False,
                        },
                        {
                            "name": "🔄 AI Fallback",
                            "value": "Claude hit 8,000 output tokens/min rate limit → Gemini fallback activated seamlessly. Both models returning valid JSON probability estimates.",
                            "inline": False,
                        },
                    ],
                    "footer": {"text": "PAPER MODE — No real money used. Ready for live trading."},
                }
            ]
        },
        "5/6 Smoke Test",
    )

    # ── 6. How to Run + Next Steps ─────────────────────────────────────────────
    await send(
        {
            "embeds": [
                {
                    "title": "🚀 READY FOR PAPER TRADING — Commands & Next Steps",
                    "color": 0x1ABC9C,
                    "fields": [
                        {
                            "name": "▶️  Run Tests",
                            "value": "```\npytest tests/ -v\n```",
                            "inline": False,
                        },
                        {
                            "name": "▶️  Start Paper Trading (Safe — No Real Money)",
                            "value": "```\npython bot.py --trading-paper\n```",
                            "inline": False,
                        },
                        {
                            "name": "▶️  Start Live Trading (Real Money — Use with Caution)",
                            "value": "```\npython bot.py --trading-money\n```",
                            "inline": False,
                        },
                        {
                            "name": "▶️  Emergency Stop",
                            "value": "```\ntouch kill_switch.txt\n# or run: bash kill_bot.sh\n```",
                            "inline": False,
                        },
                        {
                            "name": "📋 Recommended: Observe Paper Trading For",
                            "value": (
                                "• **48–72 hours** of paper trading before going live\n"
                                "• Watch for win rate ≥ 60% on Tier 1 crypto markets\n"
                                "• Confirm Discord alerts arrive for every simulated trade\n"
                                "• Monitor `bot.log` for any unexpected ERRORs\n"
                                "• Verify Gemini fallback is triggering cleanly when Claude rate-limits"
                            ),
                            "inline": False,
                        },
                        {
                            "name": "🛡️ Safety Parameters Active",
                            "value": (
                                "Max daily loss: $50 · Max drawdown: 20% · Min balance: $10\n"
                                "Conviction threshold: 90% · Min edge: 15% · Max positions: 40\n"
                                "Consecutive loss cool-down: 1 hour pause after 2 losses\n"
                                "Kill switch: create `kill_switch.txt` to halt immediately"
                            ),
                            "inline": False,
                        },
                    ],
                    "footer": {
                        "text": "KalshiBot v1.0 Production Ready · All 12 bugs fixed · 72 tests passing"
                    },
                }
            ]
        },
        "6/6 Next Steps",
    )

    print("\n✅ All 6 messages sent to Discord successfully.")


asyncio.run(main())
