"""
bot.py — Main KalshiBot orchestrator
Ties together: API client, 5 AI agents, Kelly sizing, and database logging.

Flow per cycle:
  1. Fetch N open markets
  2. Filter by price / liquidity rules
  3. For each candidate market, run all 5 agents in parallel
  4. Compute consensus → decide: buy_yes | buy_no | skip
  5. Size position via Kelly Criterion
  6. Execute (or simulate in paper mode)
  7. Log everything to SQLite
  8. Sleep → repeat
"""

import logging

# Silence Google GenAI SDK chatter (e.g. "AFC is enabled") — keep bot logs readable
logging.getLogger("google_genai").setLevel(logging.WARNING)

import warnings
import os
import argparse

# Suppress Python 3.9 EOL and NotOpenSSL warnings
warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", message=".*urllib3 v2 only supports OpenSSL 1.1.1+.*")
os.environ["PYTHONWARNINGS"] = "ignore"

import asyncio
import json
import re
import signal
import sys
import time
import threading
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Any

import config
from kalshi_api import KalshiClient, Market, Position
from agents import (
    ConsensusEngine,
    ConsensusResult,
    check_primary_health,
    groq_scan_mathematical_edge,
    openrouter_preflight_ping,
    scan_mathematical_edge,
    set_alert_callback,
    set_gemini_stack_degraded,
    set_spend_tracker,
    get_api_health,
    get_gemini_calls_since_report,
    reset_gemini_calls_since_report,
)
from spend_tracker import DailyBudgetMonitor
from portfolio import PortfolioManager, PositionSizing
from database import TradeDB
from alerts import AlertManager, TradeAlert, LossAlert, ArbitrageAlert
from reporting import get_daily_pnl_dashboard_data, check_and_update_equity_milestone
import morning_report
import pnl_tracker
import position_lots
from notifier import notify_trade_closed_discord, notify_trade_fill_discord
from market_filters import ticker_is_parlay_mve

from model_router import ModelRouter

# ─── Logging setup ────────────────────────────────────────────────────────────

from logger import setup_logging  # centralized hardened rotation


logger = logging.getLogger("bot")

# SENTINEL-X: latest Kalshi orderbook snapshot per ticker (WebSocket ingest only — no REST in WS path)
MARKET_STATE: dict[str, dict[str, Any]] = {}


def _sentinel_market_state_sink(ticker: str, payload: dict[str, Any]) -> None:
    """Bound into Kalshi WSS handler; updates global MARKET_STATE for price-move gating."""
    MARKET_STATE[ticker] = payload


def iso8601_to_epoch(iso_str: Optional[str]) -> Optional[int]:
    """Convert ISO8601 timestamp string to Unix epoch seconds, or None if invalid."""
    if not iso_str or not isinstance(iso_str, str):
        return None
    try:
        ct = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return int(ct.timestamp())
    except Exception:
        return None


def _format_close_time(close_time: Optional[str]) -> str:
    """Format market close_time for display (e.g. 'Mar 20, 2026, 5:00 PM UTC')."""
    if not close_time or not isinstance(close_time, str):
        return "—"
    try:
        ct = datetime.fromisoformat(close_time.replace("Z", "+00:00"))
        return ct.strftime("%b %d, %Y, %I:%M %p UTC")
    except Exception:
        return close_time[:19] if len(close_time) >= 19 else close_time


def calculate_slippage(expected_cents: int, actual_cents: int, side: str) -> tuple[float, bool]:
    """
    Slippage = abs(actual - expected). Returns (slippage_cents, is_high_tier0).
    High Slippage on Tier 0 scalps: difference > 1 cent ($0.01).
    """
    slippage_cents = abs(actual_cents - expected_cents)
    high_tier0 = slippage_cents > 1.0  # > $0.01 on Tier 0 scalps
    return (slippage_cents, high_tier0)


# Bad-fill cooldown: threshold (cents) and consecutive count trigger
SLIPPAGE_BAD_FILL_CENTS = 2.0
SLIPPAGE_CONSECUTIVE_TRIGGER = 3
OBSERVATION_ONLY_DURATION_SECS = 30 * 60  # 30 minutes

# Sniper Guard: cancel if the live price worsens by more than this amount
# while the Brain is thinking (2 cents = $0.02).
SNIPER_GUARD_THRESHOLD = 0.01


def _is_kalshi_maintenance_window() -> bool:
    """True during Kalshi Thursday 3–5 AM ET maintenance (08:00–10:00 UTC)."""
    now = datetime.now(timezone.utc)
    # Thursday = 3 (Monday = 0)
    return now.weekday() == 3 and 8 <= now.hour < 10


def _secs_until_maintenance_end_utc() -> float:
    """Seconds until 10:00 UTC (5 AM ET) when maintenance ends. Only valid during the window."""
    now = datetime.now(timezone.utc)
    end = now.replace(hour=10, minute=0, second=0, microsecond=0)
    if now >= end:
        end += timedelta(days=1)
    return max(0.0, (end - now).total_seconds())


class RiskGuard:
    """
    RiskGuard — automated protection against black-swan events.

    Triggers:
      - Flash Crash: total portfolio value drops >15% within 1 hour.
      - Ghost trigger (Kalshi WSS): **not** used when WSS has intentionally
        fallen back to REST (`MarketDataStream._ws_disabled`) or WebSocket was
        never expected at startup — only flash crash applies in those modes.

    Action:
      - flatline_portfolio(): cancel all orders + market-exit all positions.
    """

    def __init__(self, bot: "KalshiBot") -> None:
        self.bot = bot
        self._log = logging.getLogger("bot.riskguard")

        self._flash_crash_baseline_time: Optional[float] = None  # monotonic
        self._flash_crash_baseline_equity_cents: Optional[int] = None
        self._flash_crash_last_checked_day: Optional[str] = None  # UTC date

        self._ws_disconnected_since_monotonic: Optional[float] = None
        self._ghost_reconnect_failed_since: Optional[float] = None  # monotonic
        self._ghost_reconnect_attempts_done: bool = False
        self._panic_lock = asyncio.Lock()
        self._panic_triggered_at: Optional[float] = None  # monotonic

        # Tuneable intervals (seconds)
        self._monitor_interval_seconds: float = float(
            getattr(config, "RISKGUARD_MONITOR_INTERVAL_SECONDS", 30)
        )
        self._flash_drop_threshold_pct: float = float(getattr(config, "FLASH_CRASH_DROP_PCT", 15.0))
        self._flash_window_seconds: float = float(getattr(config, "FLASH_CRASH_WINDOW_SECONDS", 3600))
        self._ghost_disconnected_seconds: float = float(
            getattr(config, "GHOST_TRIGGER_DISCONNECTED_SECONDS", 600)
        )

        # Keep one panic action per hour to avoid liquidation loops.
        self._min_time_between_panic_seconds: float = 3600.0

        # Ghost trigger softening:
        # - attempt reconnect 3x first
        # - only Flatline if reconnect fails continuously for 5 minutes
        self._ghost_reconnect_attempts: int = 3
        self._ghost_reconnect_fail_window_seconds: float = 300.0  # 5m
        self._ghost_reconnect_attempt_timeout_seconds: float = 15.0

    async def monitor(self) -> None:
        """Run forever until the bot stops."""
        await self._refresh_flash_crash_baseline()

        while getattr(self.bot, "_running", False):
            try:
                await self._check_flash_crash()
                await self._check_ghost_trigger()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.debug("[RECOVERY] RiskGuard monitor loop error: %s", exc)

            await asyncio.sleep(self._monitor_interval_seconds)

    async def _compute_total_equity_cents(self) -> int:
        """Cash + position exposure + position unrealized PnL (proxy equity)."""
        balance_cents = await self.bot.client.get_balance()
        positions = await self.bot.client.get_positions()

        position_value_cents = 0
        for p in positions:
            pos = getattr(p, "position", 0)
            if pos != 0:
                upnl = getattr(p, "unrealized_pnl", None)
                exposure = getattr(p, "market_exposure_cents", 0)
                if upnl is not None:
                    position_value_cents += exposure + int(upnl)
                else:
                    position_value_cents += int(exposure)

        total = int(balance_cents) + int(position_value_cents)
        try:
            src = (getattr(config, "PNL_SOURCE_OF_TRUTH", "kalshi") or "kalshi").strip().lower()
            if src in ("kalshi+polymarket", "kalshi_polymarket", "kalshi+poly", "both"):
                from polymarket_api import PolymarketAPI

                p_usd = float(await PolymarketAPI().fetch_collateral_balance_usd())
                total += int(round(p_usd * 100.0))
        except Exception:
            pass
        return total

    async def _refresh_flash_crash_baseline(self) -> None:
        """Set the baseline equity used for the 1-hour flash drop detector."""
        try:
            now_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if self._flash_crash_last_checked_day == now_day and self._flash_crash_baseline_time:
                return

            self._flash_crash_baseline_equity_cents = await self._compute_total_equity_cents()
            self._flash_crash_baseline_time = time.monotonic()
            self._flash_crash_last_checked_day = now_day
        except Exception as exc:
            self._log.debug("[RECOVERY] Could not refresh flash crash baseline: %s", exc)

    async def _check_flash_crash(self) -> None:
        if not getattr(self.bot, "_running", False):
            return

        baseline_equity = self._flash_crash_baseline_equity_cents
        baseline_time = self._flash_crash_baseline_time
        if baseline_equity is None or baseline_time is None:
            await self._refresh_flash_crash_baseline()
            return

        age_seconds = time.monotonic() - baseline_time
        if age_seconds < self._flash_window_seconds:
            return

        current_equity = await self._compute_total_equity_cents()
        if baseline_equity > 0:
            drop_pct = ((baseline_equity - current_equity) / baseline_equity) * 100.0
            if drop_pct > self._flash_drop_threshold_pct:
                await self.flatline_portfolio(
                    reason=(
                        f"Flash Crash: equity dropped {drop_pct:.1f}% in ~1 hour "
                        f"(baseline=${baseline_equity/100:.2f}, now=${current_equity/100:.2f})"
                    )
                )

        # Roll baseline after each window so we keep sliding.
        self._flash_crash_baseline_equity_cents = current_equity
        self._flash_crash_baseline_time = time.monotonic()

    async def _check_ghost_trigger(self) -> None:
        if not getattr(self.bot, "_running", False):
            return

        stream = getattr(self.bot.client, "stream", None)
        if stream is None:
            return

        ws_disabled = bool(getattr(stream, "_ws_disabled", False))
        ws_expected = bool(getattr(self.bot, "_ws_expected_on_start", False))

        # Kalshi WSS intentionally off (REST fallback after 404/403/DNS, missing
        # websockets), or deployment never expected WSS: do not apply WS silence /
        # ghost flatline — trading continues on REST.
        if ws_disabled or not ws_expected:
            self._ws_disconnected_since_monotonic = None
            self._ghost_reconnect_failed_since = None
            self._ghost_reconnect_attempts_done = False
            return

        # WSS was expected and is still enabled; clear ghost timers (no legacy
        # flatline path — reconnect is handled inside MarketDataStream._listen).
        self._ws_disconnected_since_monotonic = None
        self._ghost_reconnect_failed_since = None
        self._ghost_reconnect_attempts_done = False

    async def flatline_portfolio(self, reason: str) -> None:
        """
        Cancel all open/pending orders and market-exit every active position.
        """
        async with self._panic_lock:
            now_mono = time.monotonic()
            if self._panic_triggered_at is not None:
                if now_mono - self._panic_triggered_at < self._min_time_between_panic_seconds:
                    return
            self._panic_triggered_at = now_mono

        # Always log the [PANIC] line on trigger.
        self._log.error("[PANIC] Automatic Flatline triggered due to %s. Portfolio secured.", reason)

        # High-visibility notification before we lock into Observation Only.
        pnl_snapshot: dict[str, Any] = {}
        try:
            total_equity_cents = await self._compute_total_equity_cents()
            pnl_snapshot["total_equity_cents"] = total_equity_cents
        except Exception as exc:
            self._log.debug("[RECOVERY] Could not compute equity snapshot for panic alert: %s", exc)

        try:
            asyncio.create_task(self.bot.alerts.send_panic_alert(reason=reason, pnl_snapshot=pnl_snapshot))
        except Exception as exc:
            self._log.debug("[RECOVERY] send_panic_alert scheduling failed: %s", exc)

        # Safety switch: if disabled, alert only (no liquidation).
        if not getattr(config, "AUTO_PANIC_ENABLED", True):
            try:
                asyncio.create_task(
                    self.bot.alerts.alert_general(
                        f"🚨 [PANIC] Flatline trigger detected but AUTO_PANIC_ENABLED=false.\nReason: {reason}"
                    )
                )
            except Exception:
                pass
            return

        # Perform liquidation using REST backup calls.
        try:
            self._log.warning("[RECOVERY] Flatline: canceling all open/pending orders...")
            # Clear local decision cache so we don't reuse stale market evaluations.
            try:
                cache = getattr(self.bot, "_signal_cache", None)
                if isinstance(cache, dict):
                    cache.clear()
            except Exception:
                pass

            # Cancel orders one-by-one so we can ignore 404s without triggering
            # http retry loops / rate-limit cascades.
            orders = await self.bot.client.get_orders(limit=200)
            if orders:
                cancel_attempts = 0
                for o in orders:
                    oid = (o or {}).get("order_id")
                    if not oid:
                        continue
                    try:
                        await self.bot.client.cancel_order(str(oid))
                    except Exception as exc:
                        status_code = getattr(exc, "status_code", None)
                        if status_code is None:
                            resp = getattr(exc, "response", None)
                            status_code = getattr(resp, "status_code", None)
                        if status_code == 404:
                            # Order already canceled / vanished — ignore and move on.
                            self._log.debug("[DEBUG] Order %s already closed; skipping cancel.", oid)
                        else:
                            self._log.warning("[RECOVERY] Flatline cancel failed (continuing): %s", str(exc)[:120])
                    cancel_attempts += 1
                    # Task 3: aggressive 429 avoidance during panic
                    # — slow down cancellation RPCs.
                    if cancel_attempts % 5 == 0:
                        time.sleep(1.0)
        except Exception as exc:
            self._log.warning("[RECOVERY] Flatline: cancel_all_orders failed: %s", exc)

        try:
            positions = await self.bot.client.get_positions()
        except Exception as exc:
            self._log.error("[PANIC] Flatline aborted: could not fetch positions: %s", exc)
            self._log.critical("Process exiting to trigger PM2 auto-recovery.")
            try:
                self.bot._running = False
            except Exception:
                pass
            # RiskGuard runs in a background task; os._exit(1) ensures PM2 sees a crash (like stall/WS watchdog).
            os._exit(1)

        # Exit every position via market SELL orders.
        exit_tasks = []
        for p in positions:
            pos_count = int(getattr(p, "position", 0) or 0)
            if pos_count == 0:
                continue

            ticker = getattr(p, "ticker", "")
            if not ticker:
                continue

            if pos_count > 0:
                # We hold YES contracts; exit by selling YES.
                action = "sell"
                side = "yes"
                count = pos_count
            else:
                # We hold NO contracts; exit by selling NO.
                action = "sell"
                side = "no"
                count = abs(pos_count)

            self._log.warning(
                "[RECOVERY] Flatline exit order: %s action=%s side=%s count=%d",
                ticker,
                action,
                side,
                count,
            )
            exit_tasks.append(
                asyncio.create_task(
                    self.bot.client.create_order(
                        ticker=ticker,
                        action=action,
                        side=side,
                        count=count,
                        order_type="market",
                        price=None,  # market orders don't require yes_price
                    )
                )
            )

        if exit_tasks:
            await asyncio.gather(*exit_tasks, return_exceptions=True)

        try:
            asyncio.create_task(
                self.bot.alerts.alert_general(
                    f"🚨 [PANIC] Flatline executed.\nReason: {reason}\nAll positions/orders were targeted for liquidation."
                )
            )
        except Exception:
            pass

        # Stop new trading activity after liquidation; positions/orders were targeted for exit.
        # Mark Observation Only reason so the bot can safely auto-resume later.
        if "Ghost trigger" in (reason or ""):
            self.bot._observation_only_reason = "ghost"
        else:
            self.bot._observation_only_reason = "panic"
        self.bot._ghost_resume_ready_since = None
        self.bot._observation_only_until = time.monotonic() + 3600

        self._log.critical("Process exiting to trigger PM2 auto-recovery.")
        try:
            self.bot._running = False
        except Exception:
            pass
        # RiskGuard runs in a background task; os._exit(1) ensures PM2 sees a crash (like stall/WS watchdog).
        os._exit(1)


# ─── KalshiBot ────────────────────────────────────────────────────────────────

class KalshiBot:
    def __init__(self):
        self.client    = KalshiClient()
        self.consensus = ConsensusEngine()
        # Sentinel-X Scout/Brain routing wrapper (Gemini 2.5 Flash-Lite scout + Gemini 3 Flash brain).
        self.model_router = ModelRouter(self.consensus)
        self.portfolio = PortfolioManager()
        self.db        = TradeDB()
        self.alerts    = AlertManager()
        # Wire up the alert callback so ConsensusEngine can fire Discord alerts
        # when Claude credits are exhausted and GEMINI_ONLY_MODE is activated.
        set_alert_callback(self.alerts.alert_general)
        _spend_path = Path(__file__).resolve().parent / getattr(
            config, "AI_SPEND_STATE_PATH", "data/daily_ai_spend.json"
        )
        self._daily_ai_spend = DailyBudgetMonitor(
            _spend_path, float(config.DAILY_AI_SPEND_CAP_USD)
        )
        set_spend_tracker(self._daily_ai_spend)
        self._budget_halt_sent: bool = False
        self._running: bool = True
        self._main_loop: Optional[asyncio.AbstractEventLoop] = None
        self._cycle: int = 0
        self._consecutive_kalshi_connection_failures: int = 0
        self._max_consecutive_connection_failures: int = 3
        self._ws_expected_on_start: bool = False
        self._stall_detector_seconds: float = 300.0  # 5 minutes
        self._heartbeat_interval_seconds: float = 60.0
        self._last_seen_path: Path = Path(__file__).resolve().parent / "last_seen.txt"
        self.risk_guard = RiskGuard(self)
        # Manual "green light" after RiskGuard flatline.
        self._resume_signal_path: Path = Path(__file__).resolve().parent / "data" / "resume_signal.txt"
        self._resume_signal_max_age_seconds: float = float(
            getattr(config, "RESUME_SIGNAL_MAX_AGE_SECONDS", 300.0)
        )
        # External status reporting (scripts/status_report.py)
        self._bot_status_path: Path = Path(__file__).resolve().parent / "data" / "bot_status.json"
        self._last_status_write_mono: float = 0.0
        self._status_write_interval_seconds: float = 10.0
        self._consecutive_losses: int = 0
        self._last_loss_pause_until: Optional[datetime] = None
        self._signal_cache: dict = {}          # ticker → (mid_price, consensus, timestamp)
        self._SIGNAL_CACHE_TTL_SECS: int = 300  # 5 minutes max signal age
        self._last_eval_candidates: list = []  # for crypto overdrive check
        self._crypto_traded_this_cycle: bool = False  # triggers 30s fast sleep
        # Slippage / bad-fill cooldown
        self._consecutive_high_slippage_count: int = 0
        self._observation_only_until: float = 0.0  # monotonic; no new trades until this time
        self._observation_only_reason: Optional[str] = None  # e.g. "ghost" | "slippage" | "panic"
        self._ghost_resume_ready_since: Optional[float] = None  # monotonic timestamp
        self._had_speed_priority_this_cycle: bool = False  # Tier 0/1 present → cap sleep to 10s for market refresh
        self._last_icon: str = "💰"  # Icon of the last traded market
        self.current_portfolio: set[str] = set()  # tickers we already own — never double-buy
        self.owned_tickers: set[str] = set()     # updated every cycle
        self._initial_balance: Optional[int] = None  # For drawdown kill-switch (seed capital)
        self._seed_week: Optional[int] = None        # ISO week number when seed was set (for weekly reset)
        self._fast_path_next_cycle: bool = False   # True when next cycle uses 30s sleep (crypto traded)
        self._series_bought_this_cycle: dict[str, int] = {}  # series_prefix -> count (max 2 per series)
        self._last_cycle_completed_at: float = time.monotonic()  # for /health endpoint staleness check
        self._last_daily_summary_date: Optional[str] = None  # UTC date string of last PnL/risk summary
        self._inventory_lock = asyncio.Lock()
        self.paper_inventory: dict[str, float] = {}
        self.positions_synced: bool = False
        self.positions: list[Position] = []
        # Daily loss limit: halt new orders until next calendar day (reset at midnight UTC)
        self._daily_loss_halted: bool = False
        self._daily_loss_halted_date: Optional[str] = None  # YYYY-MM-DD when halt was triggered
        # SENTINEL-X: last YES mid (¢) after a full Trinity eval — for tier 2/3 move gate
        self._sentinel_baseline_mid: dict[str, float] = {}

        try:
            from arb_agent import warm_polymarket_kalshi_map_cache

            warm_polymarket_kalshi_map_cache()
        except Exception as exc:
            logger.debug("Polymarket Kalshi map warmup skipped: %s", exc)

    # ── Dynamic position sizing (replaces hardcoded 5-contract cheap-shot cap) ─

    @staticmethod
    def calculate_position_size(
        p_win: float,
        price_cents: int,
        crypto_chest_cents: int,
        max_pct: float = 0.15,
    ) -> int:
        """
        Dynamic position sizing using conservative (quarter-)Kelly Criterion.

            f* = (b·p − q) / b   where b = (100 − price) / price

        Applied at ¼ Kelly for safety, then capped at `max_pct` (15%) of the
        Crypto War Chest.  Used for Tier 0/1 fast-path trades and as a
        replacement for the old blanket 5-contract cheap-shot cap.

        Returns the maximum number of contracts to buy (≥ 1).
        """
        if price_cents <= 0 or price_cents >= 100 or crypto_chest_cents <= 0:
            return 1
        b = (100.0 - price_cents) / price_cents
        if b <= 0:
            return 1
        q = 1.0 - p_win
        f_star = (b * p_win - q) / b
        if f_star <= 0:
            return 1
        # Quarter-Kelly reduces variance while preserving positive expectancy
        capital = (f_star * 0.25) * crypto_chest_cents
        # Hard ceiling: never risk more than max_pct of the war chest per trade
        capital = min(capital, max_pct * crypto_chest_cents)
        contracts = int(capital / price_cents)
        return max(1, contracts)

    @staticmethod
    def calculate_order_size(edge: float, conviction: float) -> tuple[int, float, str]:
        """
        Tiered order size (dollars) from edge and conviction. Protects bankroll by
        scaling bet size: small edges/scores → $1, high conviction + edge → up to $10.

        Tier thresholds from config (TIER_ORDER_SIZE_*): Tier 3 = high edge and conviction;
        Tier 2 = standard; Tier 1 = base multiplier (see config defaults).

        Returns (tier, size_dollars, reason_str).
        """
        base = config.BASE_BET_SIZE
        edge_pct = edge * 100.0
        te3, tc3 = config.TIER_ORDER_SIZE_TIER3_MIN_EDGE, config.TIER_ORDER_SIZE_TIER3_MIN_CONVICTION
        te2, tc2 = config.TIER_ORDER_SIZE_TIER2_MIN_EDGE, config.TIER_ORDER_SIZE_TIER2_MIN_CONVICTION
        m2, m3 = config.TIER_ORDER_SIZE_MULT_TIER2, config.TIER_ORDER_SIZE_MULT_TIER3
        if edge >= te3 and conviction >= tc3:
            return 3, base * m3, f"Edge {edge_pct:.1f}% / Conv {conviction:.2f}"
        if edge >= te2 and conviction >= tc2:
            return 2, base * m2, f"Edge {edge_pct:.1f}% / Conv {conviction:.2f}"
        return 1, base * 1.0, f"Edge {edge_pct:.1f}% / Conv {conviction:.2f}"

    # ── Sleep-window helpers ──────────────────────────────────────────────────

    @staticmethod
    def _sleep_window_multiplier() -> float:
        """
        Return 2.0 if the current time is inside the 2–6 AM EST low-volume window.
        US retail volume collapses; stale prices and arb lag peak during this window.
        Uses a fixed UTC-5 offset (close enough for year-round EST/EDT purposes).
        """
        est_offset = timedelta(hours=-5)
        now_est = datetime.now(timezone(est_offset))
        if 2 <= now_est.hour < 6:
            return 2.0
        return 1.0

    # Shared news constants and helpers (multiple sources: Google, CoinDesk, optional NewsAPI)
    _CONFIRMED_KWS = (
        "official", "confirms", "announces", "results",
        "confirmed", "announced", "winner", "declared",
    )
    _NEWS_STOP = frozenset(
        ("will", "be", "above", "below", "price", "the", "and", "for", "from",
         "with", "this", "that", "by", "at", "on", "to", "of", "in", "or", "than")
    )

    def _headline_confirms_outcome(self, headline: str, subject_tokens: set) -> bool:
        """True if headline contains a confirmation keyword and a subject token."""
        if not headline or not subject_tokens:
            return False
        h = headline.lower()
        if not any(kw in h for kw in self._CONFIRMED_KWS):
            return False
        return any(subj in h for subj in subject_tokens)

    # Date/time/number tokens that cause false-positive news matches (e.g. "March 20" in any article)
    _NEWS_DATE_STOP = frozenset((
        "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
        "january", "february", "march", "april", "june", "july", "august",
        "september", "october", "november", "december",
        "2024", "2025", "2026", "2027", "2028", "2029",
        "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
        "week", "month", "year", "day", "daily", "weekly", "monthly",
        "price", "rate", "level", "close", "open", "high", "low", "end",
        # Time-of-day tokens like "5pm", "edt", "est", "12pm" etc.
        "am", "pm", "edt", "est", "pdt", "pst", "cst", "cdt", "gmt", "utc",
        "1am", "2am", "3am", "4am", "5am", "6am", "7am", "8am", "9am", "10am", "11am", "12am",
        "1pm", "2pm", "3pm", "4pm", "5pm", "6pm", "7pm", "8pm", "9pm", "10pm", "11pm", "12pm",
    ))

    def _build_news_subject_tokens(self, market_title: str, market_ticker: str) -> set:
        """Subject tokens from title + ticker (crypto: btc, eth, sol).
        Date tokens are excluded to prevent false-positive date-based matches.
        """
        title_words = [w for w in market_title.replace("$", " ").replace("/", " ").split() if len(w) >= 3]
        combined_stop = self._NEWS_STOP | self._NEWS_DATE_STOP
        tokens = set(w.lower() for w in title_words if w.lower() not in combined_stop)
        # Remove pure numeric tokens (years, numbers like "20", "2026")
        tokens = {t for t in tokens if not t.isdigit()}
        t = (market_ticker or "").upper()
        if "BTC" in t or "BITCOIN" in market_title.upper():
            tokens.update(("bitcoin", "btc"))
        if "ETH" in t or "ETHEREUM" in market_title.upper():
            tokens.update(("ethereum", "eth"))
        if "SOL" in t or "SOLANA" in market_title.upper():
            tokens.update(("solana", "sol"))
        return tokens

    async def _check_google_news(self, market_title: str, subject_tokens: set) -> tuple[bool, str]:
        """Google News RSS search. Returns (True, matching_headline) or (False, '')."""
        title_words = [w for w in market_title.replace("$", " ").replace("/", " ").split() if len(w) >= 3]
        words = [w for w in title_words if w.lower() not in self._NEWS_STOP][:6]
        if not words:
            return False, ""
        query = urllib.parse.quote(" ".join(words))
        url = f"https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en"
        try:
            def _get():
                req = urllib.request.Request(url, headers={"User-Agent": "KalshiBot/1.0 (news-check)"})
                with urllib.request.urlopen(req, timeout=6) as resp:
                    return resp.read()
            data = await asyncio.to_thread(_get)
            if not data:
                return False, ""
            root = ET.fromstring(data)
            for item in list(root.iter("item"))[:10]:
                el = item.find("title")
                text = (el.text or "").strip() if el is not None else ""
                if text and self._headline_confirms_outcome(text, subject_tokens):
                    return True, text[:90]
        except Exception as exc:
            logger.debug("Google News RSS: %s", exc)
        return False, ""

    async def _check_coindesk_rss(self, subject_tokens: set) -> tuple[bool, str]:
        """CoinDesk crypto RSS (no key). Returns (True, headline) or (False, '')."""
        url = "https://www.coindesk.com/arc/outboundfeeds/rss/"
        try:
            def _get():
                req = urllib.request.Request(url, headers={"User-Agent": "KalshiBot/1.0 (news-check)"})
                with urllib.request.urlopen(req, timeout=6) as resp:
                    return resp.read()
            data = await asyncio.to_thread(_get)
            if not data:
                return False, ""
            root = ET.fromstring(data)
            for item in list(root.iter("item"))[:15]:
                el = item.find("title")
                text = (el.text or "").strip() if el is not None else ""
                if text and self._headline_confirms_outcome(text, subject_tokens):
                    return True, text[:90]
        except Exception as exc:
            logger.debug("CoinDesk RSS: %s", exc)
        return False, ""

    async def _check_newsapi(self, market_title: str, subject_tokens: set) -> tuple[bool, str]:
        """NewsAPI.org (optional, needs NEWSAPI_KEY). Returns (True, headline) or (False, '')."""
        key = getattr(config, "NEWSAPI_KEY", "") or ""
        if not key:
            return False, ""
        words = [w for w in market_title.replace("$", " ").replace("/", " ").split() if len(w) >= 3 and w.lower() not in self._NEWS_STOP][:5]
        if not words:
            return False, ""
        query = urllib.parse.quote(" ".join(words))
        url = f"https://newsapi.org/v2/everything?q={query}&language=en&pageSize=10&apiKey={key}"
        try:
            def _get():
                req = urllib.request.Request(url, headers={"User-Agent": "KalshiBot/1.0"})
                with urllib.request.urlopen(req, timeout=6) as resp:
                    return json.loads(resp.read().decode())
            data = await asyncio.to_thread(_get)
            for art in (data.get("articles") or [])[:10]:
                title = (art.get("title") or "") + " " + (art.get("description") or "")
                if title and self._headline_confirms_outcome(title, subject_tokens):
                    return True, (art.get("title") or "")[:90]
        except Exception as exc:
            logger.debug("NewsAPI: %s", exc)
        return False, ""

    # Crypto price-level market prefixes where news CANNOT confirm outcomes.
    # (e.g. a news article cannot tell you what BTC will be trading at on a future date)
    _CRYPTO_PRICE_MARKET_PREFIXES = (
        "KXBTCD", "KXETHD", "KXSOLD", "KXBTC-", "KXETH-", "KXSOL-",
        "KXBTCMAX", "KXBTCMIN", "KXETHMAX", "KXETHMIN", "KXSOLMAX", "KXSOLMIN",
        "KXETHMAXMON", "KXBTCMAXMON", "KXBTCMINMON", "KXETHMINMON",
        "KXXRP", "KXDOGE", "KXBTCRESERVE",
    )

    def _is_crypto_price_market(self, ticker: str) -> bool:
        """True for crypto binary-option price-level markets. News cannot predict crypto prices."""
        t = (ticker or "").upper()
        return any(t.startswith(p) for p in self._CRYPTO_PRICE_MARKET_PREFIXES)

    async def _fetch_news_confirmed_with_headline(self, market_title: str, market_ticker: str = "") -> tuple[bool, str]:
        """
        Multiple sources: Google News RSS, CoinDesk (crypto), optional NewsAPI.
        Returns (True, headline) if any source has a confirmed-outcome keyword + subject token match.
        DISABLED for crypto price markets — news cannot predict BTC/ETH price levels.
        """
        # News confirmation is meaningless for crypto price binary options
        if self._is_crypto_price_market(market_ticker):
            logger.debug("  [NEWS SKIP] %s — crypto price market, news cannot confirm outcome", market_ticker)
            return False, ""

        subject_tokens = self._build_news_subject_tokens(market_title, market_ticker)
        if not subject_tokens:
            return False, ""
        # Require at least 2 meaningful tokens to avoid trivial matches
        if len(subject_tokens) < 2:
            return False, ""
        is_crypto = any(
            x in (market_ticker or "").upper() or x in market_title.upper()
            for x in ("BTC", "ETH", "SOL", "BITCOIN", "ETHEREUM", "SOLANA", "KXBTC", "KXETH", "KXSOL")
        )
        tasks = [self._check_google_news(market_title, subject_tokens)]
        if is_crypto:
            tasks.append(self._check_coindesk_rss(subject_tokens))
        if getattr(config, "NEWSAPI_KEY", ""):
            tasks.append(self._check_newsapi(market_title, subject_tokens))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for i, r in enumerate(results):
            if isinstance(r, Exception):
                logger.debug("News source %s error: %s", i, r)
                continue
            ok, headline = r
            if ok and headline:
                return True, headline
        return False, ""

    async def _fetch_news_confirmed(self, market_title: str, market_ticker: str = "") -> bool:
        """Convenience wrapper — returns just bool (legacy callers)."""
        ok, _ = await self._fetch_news_confirmed_with_headline(market_title, market_ticker)
        return ok

    async def _check_news_relevance(self, market: Market, headline: str) -> bool:
        """
        Ask the AI to verify a direct causal link between the headline and the market ticker.
        Returns True only if the AI confirms a strong, direct causal link.
        NEVER relevant for crypto price markets or financial earnings unrelated to the specific event.
        """
        # Hard block: crypto price markets are never news-confirmable
        if self._is_crypto_price_market(market.ticker):
            return False

        # Hard block: financial earnings/results headlines cannot confirm prediction market outcomes
        # unless the market is specifically about that company's earnings
        _fin_keywords = ("financial results", "earnings", "quarterly", "annual report", "fiscal year",
                         "revenue", "reported", "filing", "ipo", "acquisition")
        h_lower = headline.lower()
        is_fin_news = any(kw in h_lower for kw in _fin_keywords)
        t_upper = market.ticker.upper()
        is_fin_market = any(kw in (market.title or "").lower() for kw in _fin_keywords)
        if is_fin_news and not is_fin_market:
            logger.debug("  [NEWS RELEVANCE] Rejecting financial headline for non-financial market: %s", headline[:80])
            return False

        prompt = (
            f"Market: {market.title}\n"
            f"Ticker: {market.ticker}\n"
            f"News headline: \"{headline}\"\n\n"
            "Does this headline DIRECTLY confirm or deny the specific outcome in this prediction market?\n"
            "Rules (all must be satisfied):\n"
            "1. The headline must be about the EXACT same event/entity as the market (not a related industry)\n"
            "2. The link must be CAUSAL and DIRECT — the news PROVES the outcome, not just influences it\n"
            "3. Financial earnings of crypto mining companies do NOT confirm crypto price markets\n"
            "4. Company announcements do NOT confirm BTC/ETH/SOL price predictions\n"
            "5. A date match alone (e.g. both mention 'March 20') is NOT sufficient\n"
            "Be VERY conservative — when in doubt, answer false. False positives cost real money.\n"
            "Only respond with JSON:\n"
            '{"relevant": true/false, "reason": "one sentence explanation"}'
        )
        try:
            from agents import BaseAgent
            agent = BaseAgent()
            system = (
                "You are an ultra-strict relevance classifier for financial prediction market news. "
                "Your job is to REJECT false positives. Only approve when the headline DIRECTLY proves the market outcome. "
                "Err heavily on the side of 'false'. False positives cause real financial losses."
            )
            text = await agent._call_llm(system, prompt)
            import re as _re
            m = _re.search(r"\{.*?\}", text, _re.DOTALL)
            if m:
                data = json.loads(m.group())
                relevant = bool(data.get("relevant", False))
                reason = data.get("reason", "")
                if reason:
                    logger.info("  📰 Relevance check: %s — %s", "✅ RELEVANT" if relevant else "❌ NOT relevant", reason[:100])
                return relevant
        except Exception as exc:
            logger.debug("News relevance check failed: %s — defaulting to False", exc)
        return False

    # ── Market filtering ──────────────────────────────────────────────────────

    # MVE = multi-variable event (parlay/combo bets) — not suitable for single-agent analysis
    # Prefix list: ``market_filters.PARLAY_TICKER_PREFIXES`` / ``ticker_is_parlay_mve``

    def _is_crypto_market(self, m: Any) -> bool:
        """Centralized identification for all crypto-related markets."""
        _PREFIXES = ("KXBTC", "KXETH", "KXSOL", "KXXRP", "KXDOGE", "KXUPDOWN", "KXBTC15M", "KXETH15M", "KXSOL15M", "KXBTCD")
        _KEYWORDS = ("BITCOIN", "ETHEREUM", "BTC/ETH", "SOLANA", "DOGECOIN", "HOURLY")
        
        ticker = getattr(m, 'ticker', '').upper()
        subtitle = getattr(m, 'subtitle', '').upper()
        title = getattr(m, 'title', '').upper()
        
        if any(ticker.startswith(p) for p in _PREFIXES):
            return True
        if ticker.endswith("15M") or (ticker.endswith("D") and any(c in ticker for c in ("BTC", "ETH", "SOL", "XRP", "DOGE"))):
            return True
        if any(k in subtitle for k in _KEYWORDS):
            return True
        if any(k in title for k in _KEYWORDS):
            return True
        
        if any(c in ticker for c in ("BTC", "ETH", "SOL")):
            return True
        if any(c in title.split() for c in ("BTC", "ETH", "SOL", "XRP")):
            return True
        
        return False

    @staticmethod
    def _market_matches_allowed_category(market_category: str, allowed: list[str]) -> bool:
        """
        True if Kalshi ``category`` matches any entry in ``allowed``.
        Case-insensitive; allows substring match either way (API strings vary).
        """
        if not allowed:
            return True
        mc = (market_category or "").strip().lower()
        if not mc:
            return False
        for label in allowed:
            lab = (label or "").strip().lower()
            if not lab:
                continue
            if lab == mc or lab in mc or mc in lab:
                return True
        return False

    def _is_stale_resolution_date(self, title: str) -> bool:
        """True if title references a resolution date that's already in the past. Only trade present and future."""
        if not title or not isinstance(title, str):
            return False
        text = title.lower()
        now = datetime.now(timezone.utc)
        # NOTE: Do NOT use literal substring checks like "for mar {d}" in text —
        # "for mar 2" is a substring of "for mar 20", causing false positives.
        # The full regex match below handles all cases correctly with word boundaries.
        months = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
                  "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
                  "march": 3, "january": 1, "february": 2, "april": 4, "june": 6,
                  "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12}
        month_pat = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
        day_pat = r"(\d{1,2})(?:st|nd|rd|th)?"
        # "for Mar 1", "on Mar 1", "as of Mar 1", "Mar 1 reading", "by Mar 1" (resolution/subject date)
        patterns = [
            rf"\bfor\s+{month_pat}\s*\.?\s*{day_pat}\b",
            rf"\bon\s+{month_pat}\s*\.?\s*{day_pat}\b",
            rf"\bas\s+of\s+{month_pat}\s*\.?\s*{day_pat}\b",
            rf"\b{month_pat}\s*\.?\s*{day_pat}\s+(?:reading|close|settlement)\b",
            rf"\bby\s+{month_pat}\s*\.?\s*{day_pat}\b",
        ]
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
            ref = now.replace(month=month, day=day, hour=0, minute=0, second=0, microsecond=0)
            return ref.date() < now.date()
        except (ValueError, KeyError, TypeError):
            return False

    def _filter_markets(self, markets: list[Market], open_positions: list[Position] = None, balance_cents: int = 200_000) -> list[Market]:
        """Apply price, liquidity, horizon, spread, universe (optional crypto-only / ALLOWED_CATEGORIES), and stale-date filters."""
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        filtered = []
        reasons = {"owned": 0, "parlay": 0, "status": 0, "horizon": 0, "stale": 0, "series": 0,
                   "spread": 0, "bid": 0, "ask": 0, "oi": 0, "underlying": 0, "category": 0, "pass": 0}

        # Track exposure per series
        series_exposure = {}
        open_tickers = set()
        if open_positions:
            for p in open_positions:
                if getattr(p, 'position', 0) != 0:
                    open_tickers.add(p.ticker)
                    # We'll assume the series is part of the ticker or needs a client call
                    # For now, let's use a simplified series tracking by ticker prefix
                    prefix = p.ticker.split('-')[0]
                    series_exposure[prefix] = series_exposure.get(prefix, 0) + abs(p.market_exposure_cents)

        for m in markets:
            if m.ticker in open_tickers:
                reasons["owned"] += 1; continue
            # Skip multi-leg parlay markets, but BYPASS if it's Crypto or UPDOWN (as requested)
            ticker_upper = m.ticker.upper()
            is_crypto_mve = (
                any(ticker_upper.startswith(p) for p in ("KXBTC", "KXETH", "KXSOL", "KXUPDOWN")) or
                self._is_tier0_updown(m.ticker)
            )
            
            # TRACE only when --verbose (DEBUG level)
            if reasons["parlay"] < 20:
                logger.debug(
                    "TRACE: Ticker=%s | is_crypto_mve=%s | parlay_match=%s",
                    ticker_upper, is_crypto_mve, ticker_is_parlay_mve(ticker_upper),
                )

            if not is_crypto_mve and ticker_is_parlay_mve(ticker_upper):
                reasons["parlay"] += 1; continue
            if m.status not in ("open", "active"):
                reasons["status"] += 1; continue

            # ── Optional legacy universe: only BTC, ETH (all horizons) and SOL (weekly only) ──
            if getattr(config, "SCAN_CRYPTO_UNDERLYINGS_ONLY", False):
                title_upper = (getattr(m, "title", "") or "").upper()
                is_btc = "BTC" in ticker_upper or "BTC" in title_upper
                is_eth = "ETH" in ticker_upper or "ETH" in title_upper
                is_sol = "SOL" in ticker_upper or "SOLANA" in title_upper
                # Weekly ≈ farthest-out SOL: days_left > 2 (48h), aligned with Tier 2 horizon bound.
                is_weekly_sol = False
                if is_sol and m.close_time:
                    try:
                        ct_sol = datetime.fromisoformat(m.close_time.replace("Z", "+00:00"))
                        days_left_sol = (ct_sol - now).total_seconds() / 86400
                        is_weekly_sol = days_left_sol > 2
                    except Exception:
                        is_weekly_sol = False
                if not (is_btc or is_eth or (is_sol and is_weekly_sol)):
                    reasons["underlying"] += 1
                    continue

            # ── Category allowlist (config.ALLOWED_CATEGORIES); empty = no gate ──
            allowed_cats = getattr(config, "ALLOWED_CATEGORIES", None) or []
            if allowed_cats:
                mc = getattr(m, "category", "") or ""
                if not self._market_matches_allowed_category(mc, allowed_cats) and not self._is_crypto_market(m):
                    reasons["category"] += 1
                    continue

            # ── Past resolution: only trade present and future; skip any market whose subject date is in the past ──
            raw = getattr(m, "raw", None) or {}
            title_and_sub = (
                (getattr(m, "title", "") or "")
                + " " + (getattr(m, "subtitle", "") or "")
                + " " + str(raw.get("question") or raw.get("title") or raw.get("subtitle") or "")
            )
            if self._is_stale_resolution_date(title_and_sub):
                reasons["stale"] += 1; continue

            # ── Horizon filter: skip markets outside our trading window ──────
            if m.close_time:
                try:
                    ct = datetime.fromisoformat(m.close_time.replace("Z", "+00:00"))
                    days_left = (ct - now).total_seconds() / 86400
                    if days_left > config.MAX_DAYS_TO_CLOSE:
                        reasons["horizon"] += 1; continue
                    if config.MIN_DAYS_TO_CLOSE > 0 and days_left < config.MIN_DAYS_TO_CLOSE:
                        reasons["horizon"] += 1; continue
                except Exception:
                    pass

            # ── Series Guard: prevent over-exposure to one event series ──────
            prefix = m.ticker.split('-')[0]
            max_series_cents = balance_cents * config.MAX_PCT_OF_BALANCE_PER_SERIES
            if series_exposure.get(prefix, 0) >= max_series_cents:
                reasons["series"] += 1; continue

            # ── Spread Filter: avoid "toxic" or illiquid spreads ──────────────
            spread = abs(m.yes_ask - m.yes_bid)
            
            # CRYPTO OVERRIDE: Broadened crypto bypasses liquidity filters
            is_crypto = self._is_crypto_market(m)
            
            if not is_crypto:
                if spread > config.MAX_SPREAD_CENTS:
                    reasons["spread"] += 1; continue

                if config.MIN_OPEN_INTEREST > 0 and m.open_interest < config.MIN_OPEN_INTEREST:
                    reasons["oi"] += 1; continue
                
                if not (config.MIN_MARKET_PRICE <= m.yes_bid <= config.MAX_MARKET_PRICE):
                    reasons["bid"] += 1; continue
                
                if not (config.MIN_MARKET_PRICE <= m.yes_ask <= config.MAX_MARKET_PRICE):
                    reasons["ask"] += 1; continue
            else:
                # Relaxed OI for fast-moving crypto scalps (UPDOWN or Hourly)
                # liquidity moves too fast in these for traditional filters
                is_fast_crypto = (
                    "UPDOWN" in m.ticker.upper()
                    or m.ticker.upper().endswith("15M")
                    or m.ticker.upper().startswith(("KXBTCD", "KXETHD"))
                )
                target_oi = config.MIN_OPEN_INTEREST if not is_fast_crypto else 0
                
                if target_oi > 0 and m.open_interest < target_oi:
                    reasons["oi"] += 1; continue
            
            reasons["pass"] += 1
            filtered.append(m)
        
        # Priority sorting: Tier 0 (15m UPDOWN) at absolute top, then all by closing time (ascending)
        def _priority_sort_key(m: Market) -> tuple:
            is_updown = self._is_tier0_updown(m.ticker)
            close_time = m.close_time or "9999-12-31T23:59:59Z"
            # Tier 0 = UPDOWN (15-min scalps first), Tier 1 = everything else; then by close_time asc
            return (0 if is_updown else 1, close_time)

        filtered.sort(key=_priority_sort_key)
        
        logger.info("  Filter breakdown: %s", reasons)
        return filtered

    # ── Time-Horizon Priority (15m > 1h > 1d > 1w) ─────────────────────────────
    # Tier 0 (HFT): 15m (UPDOWN or 15M suffix) OR non-hourly closing within 4h.
    # Tier 1 (Short): Hourly (KXBTCD/KXETHD or D suffix) OR closing within 24h.
    # Tier 2 (Daily): closing within 48h.  Tier 3 (Weekly): everything else.
    # Primary 15-min targets: include markets closing in 2–30 min (only exclude < 2 min for slippage).
    TIER_0_FRESHNESS_MIN_SECONDS = 120   # Skip only if < 2 min left (avoid last-second slippage)
    TIER_0_MAX_SECONDS = 4 * 3600        # Tier 0: markets closing within 4 hours
    TIER_1_MAX_SECONDS = 24 * 3600       # Tier 1: markets closing within 24 hours
    DAILY_HORIZON_SECONDS = 86400 * 2    # Tier 2: closing within 48h
    CRYPTO_CHEST_USED_UP_THRESHOLD_CENTS = 100  # Skip Tiers 2/3 if crypto chest below $1

    def _is_tier0_updown(self, ticker: str) -> bool:
        """True if 15-min market: UPDOWN-style or ticker ends with 15M. Excludes hourly KXBTCD/KXETHD (Tier 1)."""
        t = (ticker or "").upper()
        if t.endswith("15M"):
            return True
        if "UPDOWN" not in t:
            return False
        if t.startswith("KXBTCD") or t.startswith("KXETHD"):
            return False
        return True

    def _is_tier1_hourly(self, ticker: str) -> bool:
        """True if intraday/hourly crypto: KXBTCD, KXETHD, or ticker ends with D (e.g. hourly price at 5pm)."""
        t = (ticker or "").upper()
        if t.startswith("KXBTCD") or t.startswith("KXETHD"):
            return True
        if t.endswith("D") and any(c in t for c in ("BTC", "ETH", "SOL", "XRP", "DOGE", "KXBTC", "KXETH")):
            return True
        return False

    def _seconds_until_close(self, m: Any) -> Optional[float]:
        """Seconds until market close; None if no close_time or parse error."""
        ct = getattr(m, "close_time", None) or getattr(m, "closeTime", None)
        if not ct:
            return None
        try:
            close_dt = datetime.fromisoformat(str(ct).replace("Z", "+00:00"))
            now = datetime.now(timezone.utc)
            return (close_dt - now).total_seconds()
        except Exception:
            return None

    def _get_tier(self, m: Market) -> int:
        """
        Tier 0: 15-min (UPDOWN or ticker ending 15M) OR non-hourly closing within 4h.
        Tier 1: Hourly/intraday (KXBTCD, KXETHD, ticker ending D) OR closing within 24h.
        Tier 2: closing within 48h.  Tier 3: weekly+.
        """
        t = m.ticker.upper()
        secs = self._seconds_until_close(m)
        if self._is_tier0_updown(m.ticker):
            return 0
        if self._is_tier1_hourly(m.ticker):
            return 1
        if secs is not None and 0 < secs <= self.TIER_0_MAX_SECONDS:
            return 0
        if secs is not None and 0 < secs <= self.TIER_1_MAX_SECONDS:
            return 1
        # Tier 2: closing within 48h
        if secs is not None and 0 < secs <= self.DAILY_HORIZON_SECONDS:
            return 2
        return 3

    def _build_tiered_candidates(self, filtered_all: list[Market]) -> dict[int, list[Market]]:
        """
        Bucket candidates into Tier 0 (15m), 1 (1h), 2 (daily), 3 (weekly).
        Tier 0: only include if >= 2 minutes until close (freshness check).
        Tier 1 Hourly: require open_interest >= HOURLY_MIN_OPEN_INTEREST and
          >= HOURLY_NO_NEW_TRADE_SECONDS (15 min) until close to avoid late spread manipulation.
        """
        hourly_min_oi = config.HOURLY_MIN_OPEN_INTEREST
        hourly_no_trade_secs = config.HOURLY_NO_NEW_TRADE_SECONDS
        buckets: dict[int, list[Market]] = {0: [], 1: [], 2: [], 3: []}
        for m in filtered_all:
            tier = self._get_tier(m)
            if tier == 0:
                secs = self._seconds_until_close(m)
                if secs is not None and secs < self.TIER_0_FRESHNESS_MIN_SECONDS:
                    logger.debug("  [FRESHNESS] Skip %s — %.0fs left (< 2 min)", m.ticker, secs)
                    continue
            if tier == 1 and self._is_tier1_hourly(m.ticker):
                oi = getattr(m, "open_interest", 0) or 0
                secs = self._seconds_until_close(m)
                if oi < hourly_min_oi:
                    logger.debug("  [HOURLY OI] Skip %s — OI %d < %d", m.ticker, oi, hourly_min_oi)
                    continue
                if secs is not None and secs < hourly_no_trade_secs:
                    logger.debug("  [HOURLY TIMING] Skip %s — %.0fs left (< 15 min)", m.ticker, secs)
                    continue
            buckets[tier].append(m)
        # Within each tier, sort by close_time ascending (soonest first)
        for tier in (0, 1, 2, 3):
            buckets[tier].sort(key=lambda x: x.close_time or "9999-12-31T23:59:59Z")
        return buckets

    @staticmethod
    def _event_key_for_hourly(ticker: str) -> str:
        """Event key for Hourly multi-strike grouping (e.g. KXBTCD-26MAR20 from KXBTCD-26MAR20-T74250)."""
        parts = (ticker or "").split("-")
        if len(parts) <= 1:
            return ticker or ""
        return "-".join(parts[:-1])

    async def _select_top_hourly_strikes_by_edge(
        self, tier1_hourly: list[Market], top_per_event: int = 3
    ) -> list[Market]:
        """
        For Hourly events (e.g. BTC Price at 5pm), run Groq on all strikes, keep top N by edge per event.
        Returns flattened list of at most top_per_event strikes per event (by mathematical edge).
        """
        if not tier1_hourly:
            return []
        from collections import defaultdict
        groups: dict[str, list[Market]] = defaultdict(list)
        for m in tier1_hourly:
            groups[self._event_key_for_hourly(m.ticker)].append(m)
        result: list[Market] = []
        for event_key, markets in groups.items():
            scored: list[tuple[Market, float]] = []
            for m in markets:
                eye_out = await scan_mathematical_edge(m)
                edge = float(eye_out.edge) if eye_out is not None else 0.0
                scored.append((m, edge))
            scored.sort(key=lambda x: -x[1])
            for m, edge in scored[:top_per_event]:
                result.append(m)
            if scored:
                logger.debug(
                    "  [HOURLY] Event %s: top %d strikes by edge (of %d)",
                    event_key, min(top_per_event, len(scored)), len(scored),
                )
        return result

    def _save_speed_priority_to_disk(self, message: str) -> None:
        """Append speed-priority dashboard message to disk for dashboard/audit."""
        try:
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "speed_priority.log")
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"{datetime.now(timezone.utc).isoformat()} | {message}\n")
        except Exception as exc:
            logger.debug("Could not save speed_priority log: %s", exc)

    def _sentinel_current_mid_yes(self, market: Market) -> Optional[float]:
        """YES mid in cents: prefer MARKET_STATE from WSS, else REST snapshot on market."""
        tick = market.ticker
        ws = MARKET_STATE.get(tick)
        if ws and ws.get("mid_yes") is not None:
            return float(ws["mid_yes"])
        if market.yes_bid and market.yes_ask:
            return (market.yes_bid + market.yes_ask) / 2.0
        return None

    def _sentinel_should_invoke_trinity(self, market: Market, tier: int) -> tuple[bool, Optional[str]]:
        """
        Tier 2/3: skip full AI if YES mid has not moved ≥ SENTINEL_MIN_PRICE_MOVE_PCT vs last eval
        and no configured price target was crossed. Tier 0/1 passthrough when enabled.
        """
        if not getattr(config, "SENTINEL_X_PRICE_GATE_ENABLED", True):
            return (True, None)
        if getattr(config, "SENTINEL_PRICE_GATE_TIER01_PASSTHROUGH", True) and tier in (0, 1):
            return (True, None)
        mid = self._sentinel_current_mid_yes(market)
        if mid is None:
            return (True, None)
        tick = market.ticker
        prev = self._sentinel_baseline_mid.get(tick)
        if prev is None:
            return (True, None)
        if prev <= 0:
            return (True, None)
        move_pct = abs(mid - prev) / prev
        min_move = float(config.SENTINEL_MIN_PRICE_MOVE_PCT)
        if move_pct >= min_move:
            return (True, None)
        targets_map = getattr(config, "SENTINEL_PRICE_TARGET_CENTS", {}) or {}
        raw_t = targets_map.get(tick) or targets_map.get(tick.upper())
        if raw_t:
            for lvl in raw_t:
                lv = float(lvl)
                if (prev < lv <= mid) or (prev > lv >= mid):
                    return (True, None)
        return (
            False,
            f"mid {move_pct * 100:.3f}% vs last eval < {min_move * 100:.2f}% (no target cross)",
        )

    def _sentinel_after_eval_update_mid(self, market: Market) -> None:
        """Record mid after a Trinity evaluation for move-based gating."""
        mid = self._sentinel_current_mid_yes(market)
        if mid is not None:
            self._sentinel_baseline_mid[market.ticker] = mid

    def _save_params_to_disk(self, cool_down_until: Optional[datetime] = None) -> None:
        """Save 85% win-rate parameters and optional cool-down state to disk."""
        try:
            params = {
                "updated_utc": datetime.now(timezone.utc).isoformat(),
                "CONVICTION_THRESHOLD": config.CONVICTION_THRESHOLD,
                "MIN_EDGE": config.MIN_EDGE,
                "MIN_EDGE_TIER01": config.MIN_EDGE_TIER01,
                "MIN_DISTANCE_TO_STRIKE_PCT": config.MIN_DISTANCE_TO_STRIKE_PCT,
                "RTI_BYPASS_CONVICTION_TIER01": config.RTI_BYPASS_CONVICTION_TIER01,
                "loss_mitigation": "2 consecutive losses → 1 hour Cool Down",
            }
            if cool_down_until is not None:
                params["cool_down_until_utc"] = cool_down_until.isoformat()
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trading_params.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(params, f, indent=2)
        except Exception as exc:
            logger.debug("Could not save trading_params.json: %s", exc)

    # ── Price Delta Filter (RTI vs strike > 0.5%) ─────────────────────────────
    # Minimum strike value to be considered a valid asset price (not a year like 2024)
    _MIN_STRIKE_VALUE = 100.0
    # Only parse strikes from known crypto ticker prefixes
    _CRYPTO_STRIKE_PREFIXES = ("KXBTC", "KXETH", "KXSOL", "KXXRP", "KXDOGE")

    def _parse_strike_from_ticker(self, ticker: str) -> Optional[float]:
        """
        Parse strike price from crypto ticker (e.g. KXBTCD-27MAR-75000 → 75000.0).
        Only works for known crypto KX tickers — returns None for political/other tickers
        to prevent parsing years (e.g. PRES-2024-DEM → 2024) as fake strike prices.
        """
        t_upper = (ticker or "").upper()
        if not any(t_upper.startswith(pfx) for pfx in self._CRYPTO_STRIKE_PREFIXES):
            return None
        parts = t_upper.split("-")
        for p in reversed(parts):
            p = p.strip()
            if p and p.isdigit():
                val = float(p)
                if val >= self._MIN_STRIKE_VALUE:
                    return val
            # Allow trailing non-digit suffix e.g. 75K
            for i in range(len(p)):
                candidate = p[: len(p) - i].replace(".", "")
                if candidate.isdigit():
                    try:
                        val = float(p[: len(p) - i])
                        if val >= self._MIN_STRIKE_VALUE:
                            return val
                    except ValueError:
                        break
        return None

    async def _distance_to_strike_pct(self, market: Market) -> Optional[float]:
        """
        Return |RTI - strike| / strike for crypto markets, or None if unavailable.
        Only trade when distance > MIN_DISTANCE_TO_STRIKE_PCT (0.5%).
        Safe against get_live_data returning None or non-numeric values (no TypeError).
        """
        strike = self._parse_strike_from_ticker(market.ticker)
        if strike is None or strike <= 0:
            return None
        ticker_upper = market.ticker.upper()
        # Prefer RTI from Kalshi live_data; fallback to market.raw (e.g. underlying_price)
        rti: Optional[float] = None
        if getattr(market, "raw", None) and isinstance(market.raw, dict):
            raw_val = market.raw.get("underlying_price") or market.raw.get("index_price") or market.raw.get("current_value")
            if raw_val is not None:
                try:
                    rti = float(raw_val)
                except (TypeError, ValueError):
                    pass
        if rti is None:
            try:
                data_type = "btc" if "BTC" in ticker_upper else "eth" if "ETH" in ticker_upper else None
                if data_type:
                    details = await self.client.get_live_data(data_type, market.ticker)
                    if isinstance(details, dict):
                        raw_val = details.get("price") or details.get("value") or details.get("index")
                        if raw_val is not None:
                            try:
                                rti = float(raw_val)
                            except (TypeError, ValueError):
                                pass
            except Exception:
                pass
        if rti is None or rti <= 0:
            return None
        try:
            return abs(rti - strike) / strike
        except (TypeError, ZeroDivisionError):
            return None

    # ── Single market evaluation ──────────────────────────────────────────────

    async def _spacing_after_high_conviction_eval(self, res: Optional[dict]) -> None:
        """
        Pace Eye/Sniper traffic: pause between high-conviction evaluations
        that produced a trade-level consensus at/above CONVICTION_THRESHOLD.
        """
        if not res or res.get("skipped_observation"):
            return
        score = res.get("consensus")
        if score is None:
            return
        try:
            s = float(score)
        except (TypeError, ValueError):
            return
        thr = float(config.CONVICTION_THRESHOLD)
        if s >= thr:
            await asyncio.sleep(2)

    async def _evaluate_market(
        self,
        market: Market,
        balance_cents: int,
        max_contracts_override: Optional[int] = None,
        max_risk_multiplier: float = 1.0,
        crypto_chest_cents: Optional[int] = None,
        is_tier0_or_tier1: bool = False,
        is_tier1_hourly: bool = False,
    ) -> Optional[dict]:
        """
        Full pipeline for one market: agents → consensus → sizing → execute.
        Returns a result dict or None if skipped.
        When is_tier0_or_tier1 and News_Confirmed: use 20% of crypto chest and bypass 10-contract limit.
        When is_tier1_hourly: use MIN_EDGE_TIER1_HOURLY (10%) and Groq threshold 10%.
        """
        logger.info("→ Evaluating [%s] %s", market.ticker, market.title[:60])

        # Record evaluation start time for Execution Delta (Task 4)
        _eval_start = time.perf_counter()

        # ── Statistical pre-filter / Fast-Path for crypto price markets ──────
        # For ALL crypto price markets, run the log-normal model first.
        # Non-Tier 0/1: skip if edge < MIN_EDGE (saves LLM calls).
        # Tier 0/1 with edge > 25%: FAST-PATH — bypass LLM entirely, trade on math.
        from agents import _build_crypto_context, _is_crypto_price_market
        _fast_path_consensus: Optional[ConsensusResult] = None
        if _is_crypto_price_market(market.ticker):
            try:
                ctx = await _build_crypto_context(market.ticker)
                if ctx:
                    import re as _re_ctx
                    _m = _re_ctx.search(r"P\(price > strike\) ≈ ([\d.]+)%", ctx)
                    if _m:
                        stat_prob = float(_m.group(1)) / 100.0
                        implied = market.yes_ask / 100.0
                        stat_edge = abs(stat_prob - implied)
                        min_edge = config.MIN_EDGE

                        if is_tier0_or_tier1 and stat_edge > 0.25:
                            # ── FAST-PATH: LLM bypassed for Tier 0/1 ──────────
                            # Math shows > 25% edge — no need for LLM qualitative
                            # analysis.  Build ConsensusResult directly from stats.
                            _fp_side = "yes" if stat_prob > implied else "no"
                            _fp_price = (
                                market.yes_ask if _fp_side == "yes"
                                else (100 - market.yes_bid)
                            )
                            _fast_path_consensus = ConsensusResult(
                                ticker=market.ticker,
                                action=f"buy_{_fp_side}",
                                consensus_score=stat_prob,
                                agent_scores={"statistical": stat_prob},
                                agent_reasoning={
                                    "statistical": (
                                        f"Log-Normal Fast-Path: P={stat_prob:.1%}, "
                                        f"implied={implied:.1%}, edge={stat_edge:.1%} > 25%"
                                    )
                                },
                                recommended_side=_fp_side,
                                recommended_price=_fp_price,
                            )
                            logger.info(
                                "  ⚡ [FAST-PATH] %s — stat edge=%.1f%% > 25%% → bypassing LLM "
                                "| side=%s score=%.3f",
                                market.ticker, stat_edge * 100, _fp_side, stat_prob,
                            )
                        elif not is_tier0_or_tier1 and stat_edge < min_edge:
                            logger.info(
                                "  [STAT SKIP] %s — model=%.1f%% implied=%.1f%% edge=%.1f%% < %.0f%%",
                                market.ticker, stat_prob * 100, implied * 100,
                                stat_edge * 100, min_edge * 100,
                            )
                            return None
                        else:
                            logger.debug(
                                "  [STAT PASS] %s — model=%.1f%% implied=%.1f%% edge=%.1f%%",
                                market.ticker, stat_prob * 100, implied * 100, stat_edge * 100,
                            )
            except Exception as _stat_exc:
                logger.debug("Statistical pre-filter error for %s: %s", market.ticker, _stat_exc)

        # Fetch order book (best-effort; skip on failure)
        orderbook = None
        try:
            orderbook = await self.client.get_orderbook(market.ticker, depth=5)
        except Exception as exc:
            logger.debug("Could not fetch orderbook for %s: %s", market.ticker, exc)

        # Signal Caching: Reuse signal if price hasn't moved >2¢ (to save AI costs)
        # Fast-path markets skip the cache entirely — they're already bypassing the LLM.
        mid_price = (market.yes_bid + market.yes_ask) / 2

        # Sniper Guard (last-second verification):
        # Capture the starting prices right before the Brain (LLM) call so we can
        # cancel if the live price moves too far while the model is thinking.
        brain_thinking_started_at: Optional[float] = None
        brain_start_yes_bid: Optional[int] = None   # YES bid (cents)
        brain_start_yes_ask: Optional[int] = None   # YES ask (cents)
        sniper_guard_done: bool = False

        async def _run_sniper_guard_if_possible(consensus_obj: ConsensusResult) -> tuple[bool, bool]:
            """
            Returns (proceed, verified).
            - proceed=False → cancel trade
            - verified=True  → we successfully fetched orderbook and applied guard
            """
            nonlocal sniper_guard_done

            if (
                brain_thinking_started_at is None
                or brain_start_yes_bid is None
                or brain_start_yes_ask is None
                or consensus_obj.action == "skip"
                or consensus_obj.recommended_side not in ("yes", "no")
            ):
                return (True, False)

            try:
                now_orderbook = await self.client.get_orderbook(market.ticker, depth=5)
                current_yes_bid = (
                    now_orderbook.yes_bids[0][0] if now_orderbook.yes_bids else market.yes_bid
                )
                current_yes_ask = (
                    now_orderbook.yes_asks[0][0] if now_orderbook.yes_asks else market.yes_ask
                )

                if consensus_obj.recommended_side == "yes":
                    initial = brain_start_yes_ask
                    current = current_yes_ask
                else:
                    # Buying NO is equivalent to paying (100 - YES_bid) on the YES book.
                    initial = 100 - brain_start_yes_bid
                    current = 100 - current_yes_bid

                moved_cents = current - initial
                think_elapsed = (time.perf_counter() - brain_thinking_started_at) * 1000

                dynamic_threshold = int(round(SNIPER_GUARD_THRESHOLD * 100))
                logger.info("[SNIPER GUARD] Using fixed threshold %d¢.", dynamic_threshold)

                if moved_cents > dynamic_threshold:
                    # Retry once after a tiny pause to handle momentary spread spikes.
                    try:
                        await asyncio.sleep(0.5)
                        now_orderbook2 = await self.client.get_orderbook(market.ticker, depth=5)
                        current_yes_bid2 = (
                            now_orderbook2.yes_bids[0][0] if now_orderbook2.yes_bids else market.yes_bid
                        )
                        current_yes_ask2 = (
                            now_orderbook2.yes_asks[0][0] if now_orderbook2.yes_asks else market.yes_ask
                        )

                        if consensus_obj.recommended_side == "yes":
                            current2 = current_yes_ask2
                        else:
                            current2 = 100 - current_yes_bid2

                        moved_cents2 = current2 - initial
                        think_elapsed2 = (time.perf_counter() - brain_thinking_started_at) * 1000

                        if moved_cents2 > dynamic_threshold:
                            logger.info(
                                "[SNIPER GUARD] Canceled trade: Price moved from %d¢ to %d¢ while thinking (%.0fms).",
                                initial,
                                current2,
                                think_elapsed2,
                            )
                            return (False, True)

                        logger.info(
                            "[SNIPER GUARD] Price recovered on retry. Proceeding with trade. (moved %+d¢ → %+d¢, %.0fms)",
                            moved_cents,
                            moved_cents2,
                            think_elapsed2,
                        )
                        moved_cents = moved_cents2
                        current = current2
                        think_elapsed = think_elapsed2
                    except Exception:
                        # If retry fails, proceed conservatively with the cancellation.
                        logger.info(
                            "[SNIPER GUARD] Retry failed; canceling based on first check: Price moved from %d¢ to %d¢ while thinking (%.0fms).",
                            initial,
                            current,
                            think_elapsed,
                        )
                        return (False, True)

                logger.info(
                    "[SNIPER GUARD] Thinking Slippage: %+d¢ (from %d¢ to %d¢, %.0fms).",
                    moved_cents,
                    initial,
                    current,
                    think_elapsed,
                )
                sniper_guard_done = True
                return (True, True)
            except Exception as exc:
                logger.debug("Sniper Guard skipped (price re-check failed): %s", exc)
                return (True, False)

        _now_mono = time.monotonic()
        if _fast_path_consensus is not None:
            # Tier 0/1 edge > 25%: use the math-derived consensus, skip LLM and cache
            consensus = _fast_path_consensus
        elif config.PAPER_TRADING and market.ticker in self._signal_cache:
            last_price, cached_consensus, cache_ts = self._signal_cache[market.ticker]
            cache_age = _now_mono - cache_ts
            if abs(last_price - mid_price) <= 2.0 and cache_age < self._SIGNAL_CACHE_TTL_SECS:
                logger.info(
                    "  [CACHE HIT] %s price shift <= 2¢, age %.0fs. Reusing AI signal (Saved $$)",
                    market.ticker, cache_age,
                )
                consensus = cached_consensus
            else:
                if cache_age >= self._SIGNAL_CACHE_TTL_SECS:
                    logger.info("  [CACHE EXPIRE] %s signal aged %.0fs > %ds TTL — refreshing", market.ticker, cache_age, self._SIGNAL_CACHE_TTL_SECS)
                groq_threshold = config.MIN_EDGE_TIER1_HOURLY if is_tier1_hourly else None
                brain_thinking_started_at = time.perf_counter()
                brain_start_yes_bid = market.yes_bid
                brain_start_yes_ask = market.yes_ask
                consensus = await self.model_router.evaluate(
                    market, orderbook, groq_edge_threshold=groq_threshold
                )
                proceed, _verified = await _run_sniper_guard_if_possible(consensus)
                if not proceed:
                    return None
                self._signal_cache[market.ticker] = (mid_price, consensus, _now_mono)
        else:
            # 30s Tier-2 config: use Flash Lite for all tiers to keep costs low on frequent scans
            if config.SCAN_INTERVAL_SECONDS <= 30:
                mode = "quick"
            else:
                mode = "quick" if "UPDOWN" in market.ticker.upper() else "normal"
            groq_threshold = config.MIN_EDGE_TIER1_HOURLY if is_tier1_hourly else None
            brain_thinking_started_at = time.perf_counter()
            brain_start_yes_bid = market.yes_bid
            brain_start_yes_ask = market.yes_ask
            consensus = await self.model_router.evaluate(
                market, orderbook, mode=mode, groq_edge_threshold=groq_threshold
            )
            proceed, _verified = await _run_sniper_guard_if_possible(consensus)
            if not proceed:
                return None
            if config.PAPER_TRADING:
                self._signal_cache[market.ticker] = (mid_price, consensus, _now_mono)

        # ── Official Source Confirmation (information-lag detector) ─────────
        # Skipped for fast-path trades: the math edge > 25% is self-sufficient and
        # the news fetch adds 200-500 ms that erases Tier 0/1 latency advantage.
        _is_updown = "UPDOWN" in market.ticker.upper()
        news_confirmed = False
        if _fast_path_consensus is None and (not _is_updown or is_tier0_or_tier1):
            try:
                raw_news_hit, news_headline = await self._fetch_news_confirmed_with_headline(
                    market.title, getattr(market, "ticker", "")
                )
                if raw_news_hit and news_headline:
                    # Strict relevance check: AI must confirm a direct causal link
                    relevant = await self._check_news_relevance(market, news_headline)
                    if relevant:
                        news_confirmed = True
                        # News adds calibrated confidence (+10%, capped at 0.90)
                        # Never hardcode 0.99 — that overrides the AI's entire analysis
                        old_score = consensus.consensus_score
                        consensus.consensus_score = min(0.90, old_score + 0.10)
                        logger.info(
                            "  📰 NEWS BOOST %s: score %.3f → %.3f | '%s'",
                            market.ticker, old_score, consensus.consensus_score, news_headline[:70],
                        )
                        if consensus.action == "skip" and consensus.consensus_score >= config.CONVICTION_THRESHOLD:
                            consensus.action = (
                                "buy_yes"
                                if consensus.recommended_side == "yes"
                                else "buy_no"
                            )
                    else:
                        logger.info(
                            "  📰 NEWS HIT but relevance check FAILED for %s — no causal link. Headline: '%s'",
                            market.ticker, news_headline[:80],
                        )
            except Exception as _ne:
                logger.debug("News check skipped: %s", _ne)

        # NOTE: News confirmation no longer unlocks aggressive contract sizing.
        # A confirmed headline provides signal quality, not license to risk 20% of the chest.

        # ── Price Delta Filter: only trade if Distance to Strike > 0.5% ───────
        # KXBTCD/KXETHD: RTI is never available via Kalshi API for these tickers → skip check, use edge/conviction only
        _is_kx_crypto = market.ticker.upper().startswith(("KXBTCD", "KXETHD", "KXBTC", "KXETH", "KXSOL"))
        if _is_kx_crypto:
            logger.debug("  [RTI SKIP] %s — RTI not available for KX crypto series; using edge/conviction only", market.ticker)
        elif is_tier0_or_tier1 or self._is_crypto_market(market):
            try:
                distance_pct = await self._distance_to_strike_pct(market)
                min_dist = config.MIN_DISTANCE_TO_STRIKE_PCT
                if distance_pct is None:
                    score = consensus.consensus_score or 0
                    if news_confirmed and score >= 0.95:
                        logger.info(
                            "  [BYPASS] RTI unavailable but News_Confirmed + High Conviction detected. Proceeding with trade."
                        )
                    elif is_tier0_or_tier1:
                        rti_bypass = config.RTI_BYPASS_CONVICTION_TIER01
                        if score >= rti_bypass:
                            logger.info(
                                "  [BYPASS] RTI unavailable but Tier 0/1 conviction >= %.2f. Proceeding with trade.",
                                rti_bypass,
                            )
                        else:
                            logger.info("  → SKIP (RTI unavailable for %s — score %.2f < RTI bypass %.2f)", market.ticker, score, rti_bypass)
                            return None
                    else:
                        logger.info("  → SKIP (RTI unavailable for %s — cannot verify distance to strike)", market.ticker)
                        return None
                elif distance_pct <= min_dist:
                    logger.info(
                        "  → SKIP (Distance to strike %.2f%% <= %.2f%%)",
                        distance_pct * 100, min_dist * 100,
                    )
                    return None
            except Exception as exc:
                score = consensus.consensus_score or 0
                if news_confirmed and score >= 0.95:
                    logger.info(
                        "  [BYPASS] RTI unavailable but News_Confirmed + High Conviction detected. Proceeding with trade."
                    )
                elif is_tier0_or_tier1:
                    rti_bypass = config.RTI_BYPASS_CONVICTION_TIER01
                    if score >= rti_bypass:
                        logger.info(
                            "  [BYPASS] RTI unavailable but Tier 0/1 conviction >= %.2f. Proceeding with trade.",
                            rti_bypass,
                        )
                    else:
                        logger.debug("Distance-to-strike check failed (score %.2f < %.2f): %s", score, rti_bypass, exc)
                        return None
                else:
                    logger.debug("Distance-to-strike check failed: %s", exc)
                    return None

        # Enforce Minimum Edge Check: (True Prob) - (Implied Prob) >= MIN_EDGE (lower for Tier 0/1)
        # Implied probability of winning on the recommended side
        implied_prob = market.yes_ask / 100.0 if consensus.recommended_side == "yes" else (100 - market.yes_bid) / 100.0
        # Win probability must match the recommended side direction
        # For NO trades: our true win_prob = 1 - consensus_score (probability NO wins)
        p_win_directional = consensus.consensus_score if consensus.recommended_side == "yes" else (1.0 - consensus.consensus_score)
        edge = abs(p_win_directional - implied_prob)

        min_edge = config.MIN_EDGE
        if is_tier1_hourly:
            min_edge = config.MIN_EDGE_TIER1_HOURLY
        elif is_tier0_or_tier1:
            min_edge = min(min_edge, config.MIN_EDGE_TIER01)
        # Edge-threshold gate:
        # Use a tiny epsilon so edges that are exactly on the threshold (e.g. 5.0%)
        # don't get skipped due to float representation noise.
        if edge + 1e-12 < min_edge:
            logger.info("  → SKIP (Edge %.1f%% < min edge %.1f%%)", edge * 100, min_edge * 100)
            return None

        # Build the dual-model score tag for display
        if consensus.claude_score is not None:
            _score_display = (
                f"[GEMINI: {consensus.gemini_score:.2f} | CLAUDE: {consensus.claude_score:.2f}]"
                f"  combined={consensus.consensus_score:.3f}"
            )
        else:
            _score_display = (
                f"[GEMINI: {consensus.gemini_score:.2f}]"
                if consensus.gemini_score is not None
                else f"score={consensus.consensus_score:.3f}"
            )
        logger.info(
            "  Consensus: %s  action=%s  %s",
            _score_display, consensus.action, consensus.decision_tag,
        )

        # Log signal to DB regardless of outcome
        sig_id = self.db.log_signal(
            ticker=market.ticker,
            market_title=market.title,
            action=consensus.action,
            consensus_score=consensus.consensus_score,
            agent_scores=consensus.agent_scores,
            yes_bid=market.yes_bid,
            yes_ask=market.yes_ask,
            reasoning=consensus.agent_reasoning,
            inference_source=getattr(consensus, "inference_source", "GEMINI_CLOUD"),
        )

        conviction = config.CONVICTION_THRESHOLD
        rti_bypass = config.RTI_BYPASS_CONVICTION_TIER01
        # For Tier 0/1: use the lower bypass as the effective threshold, not just as an override trigger
        effective_threshold = rti_bypass if is_tier0_or_tier1 else conviction
        if is_tier0_or_tier1 and consensus.action == "skip" and (consensus.consensus_score or 0) >= rti_bypass:
            consensus.action = "buy_yes" if consensus.recommended_side == "yes" else "buy_no"
            logger.info("  [TIER 0/1] Override skip → %s (score %.2f >= %.2f)", consensus.action, consensus.consensus_score, rti_bypass)
        if consensus.action == "skip":
            logger.info("  → SKIP (score %.3f < threshold %.3f)", consensus.consensus_score, effective_threshold)
            return None

        # ── Last-second price verification ("Sniper Guard") ────────────────
        # If the live price is worse than what we saw when the Brain started
        # thinking by > 2¢, cancel the trade to avoid stale pricing.
        if (
            brain_thinking_started_at is not None
            and brain_start_yes_bid is not None
            and brain_start_yes_ask is not None
            and consensus.action != "skip"
            and consensus.recommended_side in ("yes", "no")
            and not sniper_guard_done
            and not (_fast_path_consensus is not None)
        ):
            try:
                now_orderbook = await self.client.get_orderbook(market.ticker, depth=5)
                current_yes_bid = now_orderbook.yes_bids[0][0] if now_orderbook.yes_bids else market.yes_bid
                current_yes_ask = now_orderbook.yes_asks[0][0] if now_orderbook.yes_asks else market.yes_ask

                if consensus.recommended_side == "yes":
                    initial = brain_start_yes_ask
                    current = current_yes_ask
                else:
                    # Buying NO is equivalent to paying (100 - YES_bid) on the YES book.
                    initial = 100 - brain_start_yes_bid
                    current = 100 - current_yes_bid

                moved_cents = current - initial
                think_elapsed = (time.perf_counter() - brain_thinking_started_at) * 1000

                dynamic_threshold = int(round(SNIPER_GUARD_THRESHOLD * 100))
                logger.info("[SNIPER GUARD] Using fixed threshold %d¢.", dynamic_threshold)

                if moved_cents > dynamic_threshold:
                    # Retry once after a tiny pause to handle momentary spread spikes.
                    try:
                        await asyncio.sleep(0.5)
                        now_orderbook2 = await self.client.get_orderbook(market.ticker, depth=5)
                        current_yes_bid2 = (
                            now_orderbook2.yes_bids[0][0] if now_orderbook2.yes_bids else market.yes_bid
                        )
                        current_yes_ask2 = (
                            now_orderbook2.yes_asks[0][0] if now_orderbook2.yes_asks else market.yes_ask
                        )

                        if consensus.recommended_side == "yes":
                            current2 = current_yes_ask2
                        else:
                            current2 = 100 - current_yes_bid2

                        moved_cents2 = current2 - initial
                        think_elapsed2 = (time.perf_counter() - brain_thinking_started_at) * 1000

                        if moved_cents2 > dynamic_threshold:
                            logger.info(
                                "[SNIPER GUARD] Canceled trade: Price moved from %d¢ to %d¢ while thinking (%.0fms).",
                                initial,
                                current2,
                                think_elapsed2,
                            )
                            return None

                        logger.info(
                            "[SNIPER GUARD] Price recovered on retry. Proceeding with trade. (moved %+d¢ → %+d¢, %.0fms)",
                            moved_cents,
                            moved_cents2,
                            think_elapsed2,
                        )
                        moved_cents = moved_cents2
                        current = current2
                        think_elapsed = think_elapsed2
                    except Exception:
                        # If retry fails, proceed conservatively with the cancellation.
                        logger.info(
                            "[SNIPER GUARD] Retry failed; canceling based on first check: Price moved from %d¢ to %d¢ while thinking (%.0fms).",
                            initial,
                            current,
                            think_elapsed,
                        )
                        return None

                logger.info(
                    "[SNIPER GUARD] Thinking Slippage: %+d¢ (from %d¢ to %d¢, %.0fms).",
                    moved_cents,
                    initial,
                    current,
                    think_elapsed,
                )
            except Exception as exc:
                # If we can't verify live pricing, fail open (continue) to avoid
                # missing trades entirely due to transient API issues.
                logger.debug("Sniper Guard skipped (price re-check failed): %s", exc)

        # Size position (Kelly baseline; then apply tiered sizing from edge + conviction)
        sizing: PositionSizing = self.portfolio.size_position(
            market=market,
            win_probability=consensus.consensus_score,
            side=consensus.recommended_side,
            balance_cents=balance_cents,
            max_contracts_override=max_contracts_override,
            max_risk_multiplier=max_risk_multiplier,
        )

        if not sizing.valid:
            logger.info("  → SKIP (sizing): %s", sizing.reason)
            return None

        # Tiered order sizing: override contracts from BASE_BET_SIZE × tier multiplier
        # Math-sniper: intentionally use a larger "bite size" clip (still bounded by MAX_SINGLE_ORDER_USD).
        if "[MATH-SNIPER]" in (getattr(consensus, "decision_tag", "") or ""):
            tier, size_dollars, size_reason = (
                0,
                float(getattr(config, "MAX_BET_SIZE_USD", config.MAX_SINGLE_ORDER_USD)),
                "MATH-SNIPER clip sizing",
            )
        else:
            tier, size_dollars, size_reason = self.calculate_order_size(edge, consensus.consensus_score)
        size_cents = int(size_dollars * 100)
        price_cents = sizing.price_cents
        if price_cents > 0:
            tier_contracts = max(1, size_cents // price_cents)
            tier_contracts = min(tier_contracts, balance_cents // price_cents)
            max_c = max_contracts_override if max_contracts_override is not None else self.portfolio.max_contracts
            if "[MATH-SNIPER]" in (getattr(consensus, "decision_tag", "") or ""):
                # Allow enough contracts to reach MAX_BET_SIZE_USD; execution guardrail enforces notional.
                try:
                    max_c = max(max_c, int((float(getattr(config, "MAX_BET_SIZE_USD", config.MAX_SINGLE_ORDER_USD)) * 100.0) // float(price_cents)))
                except Exception:
                    pass
            tier_contracts = min(tier_contracts, max_c)
            _judgment = float(getattr(consensus, "judgment_size_multiplier", 1.0))
            if _judgment < 1.0 and tier_contracts > 0:
                tier_contracts = max(1, int(tier_contracts * _judgment))
                logger.info(
                    "  [SENTINEL-JUDGMENT] Size multiplier %.0f%% → contracts after trim: %d",
                    _judgment * 100,
                    tier_contracts,
                )
            sizing.contracts = tier_contracts
            sizing.estimated_cost = tier_contracts * price_cents
        logger.info(
            "  [ORDER SIZING] Tier %d selected | Size: $%.2f | Reason: %s",
            tier, size_dollars, size_reason,
        )

        # Execute (or paper trade)
        # HFT exec-delta accounting: for fast-submit paths, reset the eval start so
        # exec_delta_ms reflects "decision + submit" for the fast path, not earlier discovery work.
        _eval_for_exec = _eval_start
        try:
            if (_fast_path_consensus is not None) or ("[SNIPER MATH" in (getattr(consensus, "decision_tag", "") or "")):
                _eval_for_exec = time.perf_counter()
        except Exception:
            _eval_for_exec = _eval_start
        result = await self._execute_order(
            market, consensus, sizing, sig_id,
            crypto_chest_cents=crypto_chest_cents,
            eval_start_time=_eval_for_exec,
            brain_thinking_started_at=brain_thinking_started_at,
            is_fast_path=(_fast_path_consensus is not None),
        )
        return result

    # ── Order execution ───────────────────────────────────────────────────────

    async def _execute_order(
        self,
        market: Market,
        consensus: ConsensusResult,
        sizing: PositionSizing,
        sig_id: int,
        crypto_chest_cents: Optional[int] = None,
        eval_start_time: Optional[float] = None,
        brain_thinking_started_at: Optional[float] = None,
        is_fast_path: bool = False,
    ) -> dict:
        """Place the order (real or paper) and log it.

        Args:
            crypto_chest_cents: Current Crypto War Chest budget — used for
                dynamic Kelly sizing on sub-10¢ markets (Task 2).
            eval_start_time: monotonic timestamp from the start of
                _evaluate_market, used to compute Execution Delta (Task 4).
            is_fast_path: True when the LLM was bypassed; displayed in the
                trade banner for transparency.
        """
        validator = (
            "openrouter_failover"
            if (consensus.agent_scores or {}).get("openrouter_failover") is not None
            else getattr(consensus, "validator", None)
        )

        ticker  = market.ticker
        action  = "buy"
        side    = consensus.recommended_side
        count   = sizing.contracts
        price   = sizing.price_cents
        cost    = sizing.estimated_cost
        paper   = config.PAPER_TRADING
        dry_run = bool(getattr(config, "DRY_RUN_MODE", False))
        is_crypto = any(p in ticker.upper() for p in ["BTC", "ETH"])
        is_math_sniper = "[MATH-SNIPER]" in (getattr(consensus, "decision_tag", "") or "")
        if is_math_sniper and (not hasattr(self, "positions_synced") or not self.positions_synced):
            logger.warning("[WARNING] Portfolio not fully synced. Aborting trade.")
            return None

        # Expected price at send time (model/limit price we fire with)
        expected_price_cents = price

        # Observation Only mode: no new live orders until cooldown expires
        if not paper and time.monotonic() < self._observation_only_until:
            logger.warning(
                "  ⏸️ Observation Only mode — skipping order for %s (cooldown until %.0fs from now)",
                ticker, self._observation_only_until - time.monotonic(),
            )
            return {
                "paper": False, "ticker": ticker, "skipped_observation": True,
                "observation_remaining_secs": max(0, self._observation_only_until - time.monotonic()),
            }

        # Brain decision latency (Start Thinking → Order Sent).
        # Computed immediately before order placement so it reflects
        # end-to-end decision freshness.
        decision_time_s: Optional[float] = None
        # Hard decision-time gate (HFT): if we aren't fast, we don't fire.
        # Measures eval start → order submission point (not confirmation).
        if eval_start_time is not None:
            _pre_submit_ms = (time.perf_counter() - eval_start_time) * 1000.0
            if _pre_submit_ms > 500.0:
                logger.error(
                    "[LATENCY GUARD] Aborted trade: pre-submit decision time %.0fms > 500ms (ticker=%s).",
                    _pre_submit_ms,
                    ticker,
                )
                return {
                    "paper": paper,
                    "ticker": ticker,
                    "skipped_observation": True,
                    "latency_guard_ms": _pre_submit_ms,
                }

        # ── Dynamic sizing for sub-10¢ markets (replaces blanket 5-contract cap) ─
        # v1 used a fixed 5-contract ceiling which both over-capped high-edge trades
        # and under-capped the March 14th disaster.  v2 uses Kelly math instead:
        #   • price > 8¢ + chest known → Kelly cap at 15% of Crypto War Chest
        #   • price ≤ 8¢ or no chest   → conservative hard cap of 5 contracts
        if price > 0 and price < 10:
            if crypto_chest_cents and price > 8:
                dynamic_max = self.calculate_position_size(
                    consensus.consensus_score, price, crypto_chest_cents
                )
                if count > dynamic_max:
                    logger.info(
                        "  🎯 Dynamic Kelly cap: %d¢ market → %d → %d contracts (15%% chest)",
                        price, count, dynamic_max,
                    )
                    count = dynamic_max
                    cost  = count * price
            else:
                # For MATH-SNIPER, allow larger clips but still strictly bounded by MAX_SINGLE_ORDER_USD.
                _hard_cap = 5
                try:
                    if is_fast_path and is_math_sniper:
                        max_single = float(config.MAX_SINGLE_ORDER_USD)
                        if price > 0:
                            _hard_cap = max(_hard_cap, int((max_single * 100.0) // float(price)))
                except Exception:
                    _hard_cap = 5
                if count > _hard_cap:
                    logger.info(
                        "  🛡️ Cheap-shot cap: price %d¢ ≤ 8¢ → %d → %d contracts",
                        price, count, _hard_cap,
                    )
                    count = _hard_cap
                    cost  = count * price

        # ── Max-Pain Execution Limit (Execution Guardrail) ────────────────
        # Requirement: total_trade_cost = size * price_cents / 100.
        max_single = float(config.MAX_SINGLE_ORDER_USD)
        total_trade_cost = (
            (float(count) * float(price)) / 100.0 if price is not None else 0.0
        )
        if total_trade_cost > max_single:
            sec_msg = (
                f"⚠️ [SECURITY] Trade blocked. Cost (${total_trade_cost:.2f}) "
                f"exceeded safety limit."
            )
            logger.error(sec_msg)
            try:
                asyncio.create_task(self.alerts.alert_security(sec_msg))
            except Exception:
                pass
            return None

        # Inventory cap + dry-run paper inventory ledger update are guarded by a lock
        # to prevent race conditions when multiple candidates execute concurrently.
        if is_math_sniper:
            async with self._inventory_lock:
                try:
                    if dry_run:
                        current_exposure_usd = float(self.paper_inventory.get(ticker, 0.0) or 0.0)
                    else:
                        positions = await self.client.get_positions()
                        exposure_cents = 0
                        for p in positions:
                            if getattr(p, "ticker", "") == ticker and int(getattr(p, "position", 0) or 0) != 0:
                                exposure_cents += abs(int(getattr(p, "market_exposure_cents", 0) or 0))
                        current_exposure_usd = float(exposure_cents) / 100.0

                    # Strict ONE-CLIP rule. If we hold more than $1 of this ticker, do not reload.
                    if current_exposure_usd >= 1.00:
                        logger.info(
                            "  [INVENTORY FULL] Skipping %s (exposure=$%.2f cap=$1.00 one-clip)",
                            ticker,
                            current_exposure_usd,
                        )
                        return None

                    if dry_run:
                        self.paper_inventory[ticker] = current_exposure_usd + float(total_trade_cost)
                except Exception as exc:
                    logger.warning("  [INVENTORY CHECK] %s failed: %s", ticker, exc)

        # ── Execution Delta (Task 4) — paper baseline ──────────────────────
        _exec_delta_ms: Optional[float] = None
        if eval_start_time is not None:
            _exec_delta_ms = (time.perf_counter() - eval_start_time) * 1000

        # Strict dry-run: inventory/risk checks already executed above, but never submit to Kalshi.
        if dry_run and not paper:
            logger.info(
                "[DRY RUN ACTIVE] Would have submitted order for %s | Size: %d contracts",
                ticker,
                int(count),
            )
            paper = True

        if paper:
            # ── Paper trade ────────────────────────────────────────────
            _fp_tag = " [FAST-PATH]" if is_fast_path else ""
            if is_crypto:
                self._last_icon = "₿"
                _ends = _format_close_time(getattr(market, "close_time", None))
                print(f"\n⚡⚡⚡ [ HIGH-SPEED CRYPTO TRADE{_fp_tag} ] ⚡⚡⚡")
                print("─────────────────────────────────────────")
                token = "BTC (Bitcoin)" if "BTC" in ticker.upper() else "ETH (Ethereum)"
                print(f"TOKEN  : {token}")
                print(f"TICKER : {ticker}")
                print(f"ACTION : {action.upper()} {side.upper()}")
                print(f"SIZE   : {count} contracts")
                print(f"PRICE  : {price}¢")
                print(f"COST   : ${cost/100:.2f}")
                print(f"ENDS   : {_ends}")
                if _exec_delta_ms is not None:
                    _lat_tag = " ⚠️ HIGH LATENCY" if _exec_delta_ms > 500 else ""
                    print(f"ΔEXEC  : {_exec_delta_ms:.0f} ms{_lat_tag}")
                print("─────────────────────────────────────────")
                print("│ STATUS: ✅ Order Simulated Successfully!")
                print("─────────────────────────────────────────\n")
            else:
                self._last_icon = "🏛️"
                print("\n🏛️🏛️🏛️ [ TRADITIONAL EVENT TRADE ] 🏛️🏛️🏛️")
                print("─────────────────────────────────────────")
                print(f"EVENT  : {market.title}")
                print(f"TICKER : {ticker}")
                print(f"ACTION : {action.upper()} {side.upper()}")
                print(f"SIZE   : {count} contracts")
                print(f"PRICE  : {price}¢")
                print(f"COST   : ${cost/100:.2f}")
                if _exec_delta_ms is not None:
                    _lat_tag = " ⚠️ HIGH LATENCY" if _exec_delta_ms > 500 else ""
                    print(f"ΔEXEC  : {_exec_delta_ms:.0f} ms{_lat_tag}")
                print("─────────────────────────────────────────")
                print("│ STATUS: ✅ Order Simulated Successfully!")
                print("─────────────────────────────────────────\n")

            # Compute Decision Time right before simulating "order sent".
            if brain_thinking_started_at is not None:
                current_latency = time.perf_counter() - brain_thinking_started_at
                decision_time_s = current_latency
                if current_latency > 25.0:
                    logger.error(
                        "[LATENCY GUARD] Aborted trade: Decision took %.2fs. Price may be stale.",
                        current_latency,
                    )
                    try:
                        import gc
                        gc.collect()
                    except Exception:
                        pass
                    return None

            ord_id = self.db.log_order(
                signal_id=sig_id,
                ticker=ticker,
                action=action,
                side=side,
                count=count,
                yes_price=price,
                estimated_cost=cost,
                paper=True,
                order_id=None,
                order_status="paper",
                expected_price=expected_price_cents,
                actual_fill_price=price,  # paper: no slippage
                exec_delta_ms=_exec_delta_ms,
                validator=validator,
                decision_time_s=decision_time_s,
            )
            fill_n = int(count)
            fill_px = int(price)
            cost_fill = fill_n * fill_px
            realized = position_lots.apply_kalshi_fill(
                ticker, action, side, fill_n, fill_px, paper=True
            )
            if realized:
                roi = position_lots.realized_roi_pct(realized.pnl_cents, realized.cost_basis_cents)
                asyncio.create_task(
                    notify_trade_closed_discord(
                        ticker=realized.ticker,
                        side=realized.side,
                        contracts=realized.contracts,
                        net_profit_usd=realized.pnl_cents / 100.0,
                        roi_pct=roi,
                        cost_basis_usd=realized.cost_basis_cents / 100.0,
                        is_paper=True,
                    )
                )
            # Send alert (fire and forget, non-blocking)
            asyncio.create_task(
                self.alerts.alert_trade(
                    TradeAlert(
                        ticker=ticker,
                        side=side,
                        count=fill_n,
                        price_cents=price,
                        consensus_score=consensus.consensus_score,
                        cost_cents=cost_fill,
                        edge=sizing.edge,
                        is_paper=True,
                        category=market.category,
                        action=action,
                        fill_price_cents=fill_px,
                    )
                )
            )
            return {
                "paper": True,
                "ticker": ticker,
                "side": side,
                "count": count,
                "price": price,
                "cost": cost,
                "order_db_id": ord_id,
                "consensus": consensus.consensus_score,
            }

        else:
            # ── Live trade ────────────────────────────────────────────
            _fp_tag = " [FAST-PATH]" if is_fast_path else ""
            if is_crypto:
                self._last_icon = "₿"
                _ends = _format_close_time(getattr(market, "close_time", None))
                print(f"\n⚡⚡⚡ [ HIGH-SPEED CRYPTO TRADE{_fp_tag} ] ⚡⚡⚡")
                print("─────────────────────────────────────────")
                token = "BTC (Bitcoin)" if "BTC" in ticker.upper() else "ETH (Ethereum)"
                print(f"TOKEN  : {token}")
                print(f"TICKER : {ticker}")
                print(f"ACTION : {action.upper()} {side.upper()}")
                print(f"SIZE   : {count} contracts")
                print(f"PRICE  : {price}¢")
                print(f"COST   : ${cost/100:.2f}")
                print(f"ENDS   : {_ends}")
                print("─────────────────────────────────────────")
            else:
                self._last_icon = "🏛️"
                print("\n🏛️🏛️🏛️ [ TRADITIONAL EVENT TRADE ] 🏛️🏛️🏛️")
                print("─────────────────────────────────────────")
                print(f"EVENT  : {market.title}")
                print(f"TICKER : {ticker}")
                print(f"ACTION : {action.upper()} {side.upper()}")
                print(f"SIZE   : {count} contracts")
                print(f"PRICE  : {price}¢")
                print(f"COST   : ${cost/100:.2f}")
                print("─────────────────────────────────────────")

            # Hard Latency Gate (stale-decision protection): right before
            # order placement, so it reflects Start Thinking → Order Sent.
            if brain_thinking_started_at is not None:
                current_latency = time.perf_counter() - brain_thinking_started_at
                decision_time_s = current_latency
                if current_latency > 25.0:
                    logger.error(
                        "[LATENCY GUARD] Aborted trade: Decision took %.2fs. Price may be stale.",
                        current_latency,
                    )
                    try:
                        import gc
                        gc.collect()
                    except Exception:
                        pass
                    return None

            try:
                _t_order_sent = time.perf_counter()
                order_result = await self.client.create_order(
                    ticker=ticker,
                    action=action,
                    side=side,
                    count=count,
                    order_type="limit",
                    price=price,
                    time_in_force="gtc",
                )
                _order_rtt_ms = (time.perf_counter() - _t_order_sent) * 1000
                # Execution Delta: from evaluation start to order confirmation
                if eval_start_time is not None:
                    _exec_delta_ms = (time.perf_counter() - eval_start_time) * 1000
                    _lat_tag = " ⚠️ HIGH LATENCY" if _exec_delta_ms > 500 else ""
                    print(f"│ ΔEXEC : {_exec_delta_ms:.0f} ms (order RTT: {_order_rtt_ms:.0f} ms){_lat_tag}")
                    logger.info(
                        "  ⏱️ Execution Delta: %.0f ms  (Kalshi RTT: %.0f ms)%s",
                        _exec_delta_ms, _order_rtt_ms, _lat_tag,
                    )
                    if _exec_delta_ms > 500:
                        asyncio.create_task(self.alerts.alert_general(
                            f"⚠️ HIGH LATENCY: {ticker} execution delta {_exec_delta_ms:.0f} ms "
                            f"(threshold 500 ms).  Kalshi RTT: {_order_rtt_ms:.0f} ms."
                        ))
                print("│ STATUS: ✅ Order Filled Successfully!")
                if is_crypto:
                    print("⚡ CRYPTO TRADE EXECUTED - fast cycle activated")
                print("─────────────────────────────────────────\n")

                status = order_result.status
                order_api_id = order_result.order_id
                # Retrieve actual fill price for slippage tracking (fill may appear shortly after)
                actual_fill_cents: Optional[int] = None
                try:
                    await asyncio.sleep(1.0)
                    actual_fill_cents = await self.client.get_fill_price_for_order(order_api_id, ticker=ticker)
                except Exception as _ef:
                    logger.debug("Could not fetch fill price for %s: %s", order_api_id, _ef)
                if actual_fill_cents is None and getattr(order_result, "yes_price", None):
                    actual_fill_cents = order_result.yes_price
                if actual_fill_cents is None:
                    actual_fill_cents = expected_price_cents
            except Exception as exc:
                print("│ STATUS: ❌ Order Rejected by Kalshi")
                print(f"│ Reason : {exc}")
                print("─────────────────────────────────────────\n")
                
                logger.error("  ❌ Order failed: %s", exc)
                self.db.log_order(
                    signal_id=sig_id, ticker=ticker, action=action, side=side,
                    count=count, yes_price=price, estimated_cost=cost,
                    paper=False, order_status="failed", error_msg=str(exc),
                    validator=validator,
                    decision_time_s=decision_time_s,
                )
                return {"paper": False, "ticker": ticker, "error": str(exc)}

            filled_n = int(getattr(order_result, "filled_count", 0) or 0) or int(count)
            fill_px = int(actual_fill_cents if actual_fill_cents is not None else price)
            cost_fill = filled_n * fill_px

            ord_id = self.db.log_order(
                signal_id=sig_id,
                ticker=ticker,
                action=action,
                side=side,
                count=count,
                yes_price=price,
                estimated_cost=cost,
                paper=False,
                order_id=order_api_id,
                order_status=status,
                expected_price=expected_price_cents,
                actual_fill_price=actual_fill_cents,
                exec_delta_ms=_exec_delta_ms if eval_start_time else None,
                validator=validator,
                decision_time_s=decision_time_s,
            )

            realized = position_lots.apply_kalshi_fill(
                ticker, action, side, filled_n, fill_px, paper=False
            )
            if realized:
                roi = position_lots.realized_roi_pct(realized.pnl_cents, realized.cost_basis_cents)
                asyncio.create_task(
                    notify_trade_closed_discord(
                        ticker=realized.ticker,
                        side=realized.side,
                        contracts=realized.contracts,
                        net_profit_usd=realized.pnl_cents / 100.0,
                        roi_pct=roi,
                        cost_basis_usd=realized.cost_basis_cents / 100.0,
                        is_paper=False,
                    )
                )

            # Slippage tracking and bad-fill cooldown
            slip_cents, high_tier0 = calculate_slippage(expected_price_cents, actual_fill_cents, side)
            if slip_cents > SLIPPAGE_BAD_FILL_CENTS:
                self._consecutive_high_slippage_count += 1
                logger.warning(
                    "  📉 Slippage: %.2f¢ (expected %d¢ → filled %d¢) — consecutive bad fills: %d",
                    slip_cents, expected_price_cents, actual_fill_cents, self._consecutive_high_slippage_count,
                )
                if self._consecutive_high_slippage_count >= SLIPPAGE_CONSECUTIVE_TRIGGER:
                    self._observation_only_until = time.monotonic() + OBSERVATION_ONLY_DURATION_SECS
                    logger.error(
                        "  🚨 High Market Slippage Detected — entering 30-minute Observation Only mode"
                    )
                    asyncio.create_task(
                        self.alerts.alert_general(
                            "🚨 **CRITICAL: High Market Slippage Detected - Possible Liquidity Crunch**\n"
                            f"3 consecutive trades with slippage > {SLIPPAGE_BAD_FILL_CENTS:.0f}¢. "
                            "Bot is in **30-minute Observation Only** mode to protect capital."
                        )
                    )
            else:
                self._consecutive_high_slippage_count = 0
            if high_tier0 and "UPDOWN" in ticker.upper():
                logger.info("  ⚠️ High Slippage (Tier 0): %.2f¢", slip_cents)

            # Send alert (fire and forget, non-blocking)
            asyncio.create_task(
                self.alerts.alert_trade(
                    TradeAlert(
                        ticker=ticker,
                        side=side,
                        count=filled_n,
                        price_cents=price,
                        consensus_score=consensus.consensus_score,
                        cost_cents=cost_fill,
                        edge=sizing.edge,
                        is_paper=False,
                        category=market.category,
                        action=action,
                        fill_price_cents=fill_px,
                    )
                )
            )
            return {
                "paper": False,
                "ticker": ticker,
                "side": side,
                "count": filled_n,
                "price": fill_px,
                "cost": cost_fill,
                "order_db_id": ord_id,
                "order_api_id": order_api_id,
                "status": status,
                "consensus": consensus.consensus_score,
                "is_crypto": is_crypto,
                "is_fast_path": is_fast_path,
                "exec_delta_ms": _exec_delta_ms if eval_start_time else None,
                "slippage_cents": slip_cents,
                "expected_price": expected_price_cents,
                "actual_fill_price": actual_fill_cents,
            }

    async def _run_polymarket_cross_arb_phase(self, candidates: list) -> None:
        """Cross-venue lock-in scan (Polymarket CLOB vs Kalshi). Live Kalshi+Polymarket orders when sim is off and not paper mode."""
        try:
            from arb_agent import run_phase0_polymarket_arb

            await run_phase0_polymarket_arb(self, candidates)
        except ImportError as exc:
            logger.warning("Polymarket arb skipped (missing dependency): %s", exc)
        except Exception as exc:
            logger.warning("Polymarket arb phase failed: %s", exc)

    # ── Arbitrage execution ───────────────────────────────────────────────────

    async def _execute_arbitrage(
        self,
        market: Market,
        yes_ask: int,
        no_ask_price: int,
        profit_per_set: int,
        balance_cents: int,
        liquidity_limit: int = 10,
    ) -> Optional[dict]:
        """
        Execute a risk-free arbitrage: buy YES + NO simultaneously.
        Bypasses standard contract limits to capture maximum available liquidity.
        Uses up to 95% of total wallet balance for risk-free gains.
        """
        ticker = market.ticker
        total_cost = yes_ask + no_ask_price
        if total_cost <= 0:
            return None

        # Size: Maximum affordable sets within 50% of balance, capped by order book liquidity
        # 50% cap prevents catastrophic exposure if one arb leg fails to fill
        wallet_limit_sets = int((balance_cents * 0.50) // total_cost)
        max_sets = min(wallet_limit_sets, liquidity_limit)
        
        if max_sets < 1:
            logger.info("  💎 ARB SKIP: insufficient balance or liquidity for %s", ticker)
            return None

        locked_profit = profit_per_set * max_sets

        # ── Diamond Ticket UI ─────────────────────────────────────────────────
        print(f"\n💎💎💎 [ RISK-FREE ARBITRAGE ] 💎💎💎")
        print(f"─────────────────────────────────────────")
        print(f"MARKET  : {ticker}")
        print(f"YES @   : {yes_ask}¢")
        print(f"NO @    : {no_ask_price}¢")
        print(f"SUM     : {total_cost}¢  (Profit: {profit_per_set}¢ per set)")
        print(f"SETS    : {max_sets}")
        print(f"ACTION  : BUY BOTH (Locked Profit)")
        print(f"─────────────────────────────────────────")

        # Log signal — consensus_score=1.0 (mathematical certainty, not a model estimate)
        sig_id = self.db.log_signal(
            ticker=ticker,
            market_title=market.title,
            action="arbitrage",
            consensus_score=1.0,
            agent_scores={"phase0_arb": 1.0},
            yes_bid=yes_ask,
            yes_ask=yes_ask,
            reasoning={"phase0": f"ARB: YES@{yes_ask}¢ + NO@{no_ask_price}¢ = {total_cost}¢ < 99¢"},
        )

        if config.PAPER_TRADING:
            print(f"│ STATUS: ✅ Arbitrage Simulated  —  Locked profit: ${locked_profit/100:.2f}")
            print(f"─────────────────────────────────────────\n")
            self.db.log_order(
                signal_id=sig_id, ticker=ticker, action="buy", side="yes",
                count=max_sets, yes_price=yes_ask, estimated_cost=yes_ask * max_sets,
                paper=True, order_id=None, order_status="paper",
            )
            self.db.log_order(
                signal_id=sig_id, ticker=ticker, action="buy", side="no",
                count=max_sets, yes_price=no_ask_price, estimated_cost=no_ask_price * max_sets,
                paper=True, order_id=None, order_status="paper",
            )
            position_lots.apply_kalshi_fill(
                ticker, "buy", "yes", max_sets, yes_ask, paper=True
            )
            position_lots.apply_kalshi_fill(
                ticker, "buy", "no", max_sets, no_ask_price, paper=True
            )
            asyncio.create_task(
                notify_trade_fill_discord(
                    venue="Kalshi",
                    action="buy",
                    side="yes",
                    ticker=ticker,
                    size=max_sets,
                    price_cents=yes_ask,
                    total_value_usd=(max_sets * yes_ask) / 100.0,
                    is_paper=True,
                )
            )
            asyncio.create_task(
                notify_trade_fill_discord(
                    venue="Kalshi",
                    action="buy",
                    side="no",
                    ticker=ticker,
                    size=max_sets,
                    price_cents=no_ask_price,
                    total_value_usd=(max_sets * no_ask_price) / 100.0,
                    is_paper=True,
                )
            )
            asyncio.create_task(
                self.alerts.alert_arbitrage(ArbitrageAlert(
                    ticker=ticker, yes_cost=yes_ask, no_cost=no_ask_price,
                    quantity=max_sets, is_paper=True,
                ))
            )
            return {"arb": True, "paper": True, "ticker": ticker, "profit_cents": locked_profit}

        else:
            # Live: fire both legs concurrently — every millisecond counts
            try:
                yes_result, no_result = await asyncio.gather(
                    self.client.create_order(
                        ticker=ticker, action="buy", side="yes",
                        count=max_sets, order_type="limit",
                        price=yes_ask, time_in_force="gtc",
                    ),
                    self.client.create_order(
                        ticker=ticker, action="buy", side="no",
                        count=max_sets, order_type="limit",
                        price=no_ask_price, time_in_force="gtc",
                    ),
                )
                print(f"│ STATUS: ✅ ARBITRAGE LOCKED  —  Profit: ${locked_profit/100:.2f}")
                print(f"│ YES: {yes_result.order_id}  ({yes_result.status})")
                print(f"│ NO : {no_result.order_id}  ({no_result.status})")
                print(f"─────────────────────────────────────────\n")
                self.db.log_order(
                    signal_id=sig_id, ticker=ticker, action="buy", side="yes",
                    count=max_sets, yes_price=yes_ask, estimated_cost=yes_ask * max_sets,
                    paper=False, order_id=yes_result.order_id, order_status=yes_result.status,
                )
                self.db.log_order(
                    signal_id=sig_id, ticker=ticker, action="buy", side="no",
                    count=max_sets, yes_price=no_ask_price, estimated_cost=no_ask_price * max_sets,
                    paper=False, order_id=no_result.order_id, order_status=no_result.status,
                )
                yfc = int(getattr(yes_result, "filled_count", 0) or 0) or max_sets
                nfc = int(getattr(no_result, "filled_count", 0) or 0) or max_sets
                ypx = int(getattr(yes_result, "yes_price", None) or yes_ask)
                _yn = int(getattr(no_result, "yes_price", None) or 0)
                npx = (100 - _yn) if _yn else no_ask_price
                position_lots.apply_kalshi_fill(ticker, "buy", "yes", yfc, ypx, paper=False)
                position_lots.apply_kalshi_fill(ticker, "buy", "no", nfc, npx, paper=False)
                asyncio.create_task(
                    notify_trade_fill_discord(
                        venue="Kalshi",
                        action="buy",
                        side="yes",
                        ticker=ticker,
                        size=yfc,
                        price_cents=ypx,
                        total_value_usd=(yfc * ypx) / 100.0,
                        is_paper=False,
                    )
                )
                asyncio.create_task(
                    notify_trade_fill_discord(
                        venue="Kalshi",
                        action="buy",
                        side="no",
                        ticker=ticker,
                        size=nfc,
                        price_cents=npx,
                        total_value_usd=(nfc * npx) / 100.0,
                        is_paper=False,
                    )
                )
                asyncio.create_task(
                    self.alerts.alert_arbitrage(ArbitrageAlert(
                        ticker=ticker, yes_cost=yes_ask, no_cost=no_ask_price,
                        quantity=max_sets, is_paper=False,
                    ))
                )
                return {"arb": True, "paper": False, "ticker": ticker, "profit_cents": locked_profit}

            except Exception as exc:
                print(f"│ STATUS: ❌ Arbitrage execution failed: {exc}")
                print(f"─────────────────────────────────────────\n")
                logger.error("Arbitrage execution failed for %s: %s", ticker, exc)
                return None

    # ── Scan cycle ────────────────────────────────────────────────────────────

    async def _run_cycle(self):
        """Execute one evaluation/trading cycle."""
        self._cycle += 1
        logger.info("Starting Cycle #%d", self._cycle)
        print("⚡ CRYPTO SCAN: ACTIVE")

        # ── Loss Spiral Guard: check for consecutive losses ──────────────────
        now = datetime.now(timezone.utc)
        if hasattr(self, '_last_loss_pause_until') and self._last_loss_pause_until and now < self._last_loss_pause_until:
            wait_time = self._last_loss_pause_until - now
            logger.warning("Bot is PAUSED due to consecutive losses. Resuming in %s", wait_time)
            return

        # Loss Mitigation: 2 consecutive losses → 1 hour Cool Down
        recent_trades = self.db.get_recent_closed_trades(limit=2, paper=False)
        if len(recent_trades) >= 2 and all((t.get('pnl') or t.get('pnl_cents') or 0) < 0 for t in recent_trades):
            logger.warning("🧊 COOL DOWN: 2 consecutive losses detected. Pausing 1 hour for volatility to stabilize.")
            self._last_loss_pause_until = now + timedelta(hours=1)
            self._save_params_to_disk(cool_down_until=self._last_loss_pause_until)
            asyncio.create_task(
                self.alerts.alert_loss(
                    LossAlert(
                        alert_type="consecutive_losses",
                        message="2 consecutive losing trades. Cool Down 1 hour.",
                        severity="high",
                    )
                )
            )
            return

        # ── Safety Checks ──
        if os.path.exists(config.KILL_SWITCH_FILE):
            logger.critical("🚨 KILL SWITCH ACTIVATED 🚨 File '%s' found. Halting.", config.KILL_SWITCH_FILE)
            self._running = False
            return 0

        # Daily loss limit: read from .env (MAX_DAILY_LOSS_CENTS). Halt new orders until next calendar day.
        today_str = datetime.now(timezone.utc).date().isoformat()
        if getattr(self, "_daily_loss_halted", False) and getattr(self, "_daily_loss_halted_date", None) != today_str:
            self._daily_loss_halted = False
            self._daily_loss_halted_date = None
            logger.info("  📅 New calendar day — daily loss halt cleared. Resuming trading.")
        today_pnl_cents = self.db.get_today_realized_pnl_cents()
        if today_pnl_cents <= -config.MAX_DAILY_LOSS_CENTS:
            if not getattr(self, "_daily_loss_halted", False):
                self._daily_loss_halted = True
                self._daily_loss_halted_date = today_str
                daily_loss_dollars = abs(today_pnl_cents) / 100.0
                logger.critical(
                    "🚨 MAX DAILY LOSS REACHED 🚨 Down $%.2f today (limit $%.2f). Halting new orders until next day.",
                    daily_loss_dollars, config.MAX_DAILY_LOSS_CENTS / 100.0,
                )
                asyncio.create_task(
                    self.alerts.alert_loss(
                        LossAlert(
                            alert_type="daily_loss",
                            message=f"Daily loss limit reached: ${daily_loss_dollars:.2f} down today (limit ${config.MAX_DAILY_LOSS_CENTS / 100:.2f}). No new orders until next calendar day.",
                            severity="critical",
                        )
                    )
                )
            return 0  # skip cycle; bot keeps running, resumes next day

        orders_placed: int = 0
        evaluated_tickers: list[str] = []
        self._crypto_traded_this_cycle: bool = False
        self._series_bought_this_cycle = {}
        self._series_diversity_skip_logged = set()

        # ── Fetch balance + positions concurrently (saves one full RTT) ─────────
        # Fetch balance and positions (sequential to satisfy linter type-inference)
        try:
            # Ensure Kalshi HTTP session is bound to this active loop before first cycle call.
            ensure = getattr(self.client, "_ensure_session", None)
            if callable(ensure):
                await ensure()
            balance_cents = await self.client.get_balance()
        except Exception as balance_err:
            if config.PAPER_TRADING:
                logger.warning("Could not fetch balance: %s — using $250 default for PAPER TRADING", balance_err)
                balance_cents = 25_000
            else:
                logger.error("Could not fetch LIVE balance: %s — aborting cycle", balance_err)
                return 0
        if (not config.PAPER_TRADING) and int(balance_cents) <= 0:
            cached_equity_usd = float(pnl_tracker.get_last_known_good_equity_usd(floor_usd=100.0))
            if cached_equity_usd > 100.0:
                balance_cents = int(round(cached_equity_usd * 100.0))
                logger.warning(
                    "Live balance returned $0.00; using cached last-known equity $%.2f for cycle sizing",
                    cached_equity_usd,
                )
        
        try:
            positions = await self.client.get_positions()
            self.positions = positions
            self.positions_synced = True
        except Exception as pos_err:
            logger.debug("Could not fetch positions: %s", pos_err)
            positions = []

        logger.info("  %s Balance (live): $%.2f", self._last_icon, balance_cents / 100)
        # P&L ground truth: snapshot live balance at cycle start (source of truth for daily balance series).
        try:
            self.db.update_daily_balance(balance_cents)
        except Exception:
            pass

        # ── Total Equity = Cash + Market Value of Open Positions ──────────────
        # Cost basis estimate: Kalshi doesn't return market_value directly,
        # so we use the mid-price of each position as a proxy.
        position_value_cents = 0
        for p in positions:
            pos = getattr(p, "position", 0)
            if pos != 0:
                # unrealized_pnl is the most direct way to get current value
                upnl = getattr(p, "unrealized_pnl", None)
                exposure = getattr(p, "market_exposure_cents", 0)
                if upnl is not None:
                    position_value_cents += exposure + upnl
                else:
                    position_value_cents += exposure  # fallback: cost basis only
        total_equity_cents = balance_cents + position_value_cents
        # Optional: include Polymarket collateral in "total equity" for seed/drawdown
        # when PNL is configured to treat Kalshi+Polymarket as combined equity.
        try:
            src = (getattr(config, "PNL_SOURCE_OF_TRUTH", "kalshi") or "kalshi").strip().lower()
            if src in ("kalshi+polymarket", "kalshi_polymarket", "kalshi+poly", "both"):
                from polymarket_api import PolymarketAPI

                fallback_poly = float(getattr(config, "POLY_COLLATERAL_FALLBACK_USD", 0.0) or 0.0)
                try:
                    p_usd = float(await PolymarketAPI().fetch_collateral_balance_usd())
                    if p_usd <= 0.0 and fallback_poly > 0.0:
                        logger.warning(
                            "  📊 Polymarket collateral returned $0.00; forcing fallback $%.2f",
                            fallback_poly,
                        )
                        p_usd = fallback_poly
                except Exception as exc:
                    p_usd = fallback_poly
                    if p_usd > 0:
                        logger.warning(
                            "  📊 Polymarket collateral unreachable; using fallback $%.2f (%s)",
                            p_usd,
                            exc,
                        )
                total_equity_cents += int(round(p_usd * 100.0))
        except Exception:
            pass
        if position_value_cents:
            logger.info(
                "  📊 Total Equity: $%.2f (cash $%.2f + positions $%.2f)",
                total_equity_cents / 100,
                balance_cents / 100,
                position_value_cents / 100,
            )
        else:
            # Always log equity when combining venues so operators can sanity-check bankroll.
            if src in ("kalshi+polymarket", "kalshi_polymarket", "kalshi+poly", "both"):
                logger.info("  📊 Total Equity: $%.2f (cash $%.2f + positions $0.00)", total_equity_cents / 100, balance_cents / 100)

        # ── Seed Capital: set once, ratchet up on wins, reset weekly ──────────
        now_week = datetime.now(timezone.utc).isocalendar()[1]
        if self._initial_balance is None or self._seed_week != now_week:
            if self._initial_balance is None:
                # First run: seed = total equity
                self._initial_balance = total_equity_cents
                self._seed_week = now_week
                logger.info("  🛡️ Seed Capital Set: $%.2f", self._initial_balance / 100)
            else:
                # New week: reset seed to current total equity (fresh baseline)
                old_seed = self._initial_balance
                self._initial_balance = total_equity_cents
                self._seed_week = now_week
                logger.info(
                    "  🔄 Seed Capital Reset (new week): $%.2f → $%.2f",
                    old_seed / 100, self._initial_balance / 100,
                )
        elif total_equity_cents > self._initial_balance:
            # Ratchet up: if we're winning, raise the seed floor so drawdown is from the new high
            old_seed = self._initial_balance
            self._initial_balance = total_equity_cents
            logger.info(
                "  📈 Seed Capital Ratcheted Up: $%.2f → $%.2f (protecting profits)",
                old_seed / 100, self._initial_balance / 100,
            )

        # ── Drawdown Kill-Switch (uses Total Equity, not just cash) ────────────
        if isinstance(total_equity_cents, int) and total_equity_cents >= 500 and self._initial_balance > 0:
            drawdown = (self._initial_balance - total_equity_cents) / self._initial_balance
            if drawdown >= config.MAX_DRAWDOWN_PCT:
                logger.critical(
                    "🚨 CRITICAL DRAWDOWN DETECTED: %.1f%% (equity $%.2f vs seed $%.2f)",
                    drawdown * 100, total_equity_cents / 100, self._initial_balance / 100,
                )
                print("\n🛑 CRITICAL DRAWDOWN DETECTED. Trading halted to protect remaining capital.")
                asyncio.create_task(self.alerts.alert_general(
                    "🛑 CRITICAL DRAWDOWN DETECTED. Trading halted to protect remaining capital."
                ))
                await self.client.cancel_all_orders()
                self._running = False
                return 0

        # No-op placeholders for previously combined checks

        # Refresh Portfolio Memory (owned_tickers)
        self.owned_tickers = {
            p.ticker for p in positions if getattr(p, "position", 0) != 0
        }
        if self.owned_tickers:
            logger.info("  Portfolio Memory: %d active position(s)", len(self.owned_tickers))

        # Only count positions with a non-zero contract count (settled/closed positions return 0)
        active_positions = [p for p in positions if getattr(p, "position", 0) != 0]
        can_trade, guard_reason = self.portfolio.portfolio_risk_check(
            open_positions=len(active_positions),
            balance_cents=balance_cents,
        )
        if not can_trade:
            logger.info("  Portfolio guard: %s — skipping cycle", guard_reason)
            return 0
        # Safety rail: skip all new trades if total open exposure exceeds MAX_TOTAL_EXPOSURE
        max_exposure_dollars = config.MAX_TOTAL_EXPOSURE
        total_exposure_cents = sum(
            getattr(p, "market_exposure_cents", 0) or 0 for p in active_positions
        )
        if total_exposure_cents > max_exposure_dollars * 100:
            logger.info(
                "  Portfolio guard: total exposure $%.2f > $%.2f (MAX_TOTAL_EXPOSURE) — skipping new trades",
                total_exposure_cents / 100, max_exposure_dollars,
            )
            return 0

        # ── Portfolio Partitions ──
        crypto_chest = int(balance_cents * config.CRYPTO_ALLOCATION_PCT)
        traditional_chest = int(balance_cents * config.TRADITIONAL_ALLOCATION_PCT)
        
        # ── Market Visibility: Paginated Firehose + Targeted Crypto ───────────
        try:
            # 1. Broad Scan (up to 2000 markets) for arbitrage and traditional
            markets = []
            cursor = ""
            for _ in range(2):
                batch, cursor = await self.client.get_markets(limit=1000, status="open", cursor=cursor)
                if not batch: break
                markets.extend(batch)
                if not cursor: break

            # 2. Targeted Crypto Event Discovery (Crucial for Elections Bridge)
            crypto_markets = []
            all_events = []
            try:
                # Deep scan: fetch up to 3000 events to find the crypto series
                # (Crypto was found starting at index 1300+ on this bridge)
                cursor = ""
                for _ in range(15): 
                    ev_batch, cursor = await self.client.get_events(limit=200, status="open", cursor=cursor)
                    if not ev_batch: break
                    all_events.extend(ev_batch)
                    if not cursor: break

                crypto_event_tickers = []
                # Product keywords: 15-min (KXBTC15M, KXETH15M, KXSOL15M), hourly/intraday (KXBTCD), UPDOWN, and prefixes
                _CRYPTO_PREFIXES = ("KXBTC", "KXETH", "KXSOL", "KXXRP", "KXDOGE", "KXUPDOWN", "KXBTC15M", "KXETH15M", "KXSOL15M", "KXBTCD")
                _TITLE_KWS = ["BITCOIN", "ETHEREUM", "SOLANA", "DOGECOIN", "XRP", "BTC", "ETH", "SOL", "UPDOWN", "HOURLY"]
                for e in all_events:
                    title = e.get("title", "").upper()
                    ticker = (e.get("event_ticker") or "").upper()
                    title_words = title.replace("/", " ").replace("-", " ").replace("?", " ").split()
                    # Prefix/keyword match
                    is_crypto = any(p in ticker for p in _CRYPTO_PREFIXES) or any(kw in title_words for kw in _TITLE_KWS)
                    # Suffix: 15M = 15-minute markets, D = intraday/hourly (e.g. KXBTCD, event tickers ending in D)
                    if not is_crypto and ticker:
                        if ticker.endswith("15M") or (ticker.endswith("D") and any(c in ticker for c in ("BTC", "ETH", "SOL", "XRP", "DOGE"))):
                            is_crypto = True
                    if is_crypto:
                        crypto_event_tickers.append(e.get("event_ticker", ""))
                # Prioritize 15m (15M suffix, UPDOWN) then hourly (D), then rest
                def _crypto_priority(t: str) -> tuple[int, str]:
                    u = (t or "").upper()
                    if u.endswith("15M") or "UPDOWN" in u:
                        return (0, u)
                    if u.endswith("D") or "KXBTCD" in u or "KXETHD" in u:
                        return (1, u)
                    return (2, u)
                crypto_event_tickers.sort(key=_crypto_priority)
                if crypto_event_tickers:
                    logger.info(f"  Discovered {len(crypto_event_tickers)} crypto events (e.g. {crypto_event_tickers[:5]})")
                    # Fetch ALL sub-markets per event (all strikes for Hourly Range etc.)
                    for et in crypto_event_tickers[:50]:
                        m_batch = await self.client.get_event_markets_all(et)
                        crypto_markets.extend(m_batch)
            except Exception as e:
                logger.warning("Targeted crypto discovery failed: %s", e)
            
            # Combine and deduplicate
            unique_ticker_map = {m.ticker: m for m in markets}
            for cm in crypto_markets:
                unique_ticker_map[cm.ticker] = cm
            markets = list(unique_ticker_map.values())
            # Explicit 15m / hourly fallback: if no Tier 0/1 crypto yet, try event tickers matching 15M or D
            has_updown = any(self._is_tier0_updown(m.ticker) for m in markets)
            has_hourly = any(self._is_tier1_hourly(m.ticker) for m in markets)
            if (not has_updown or not has_hourly) and all_events:
                fallback_events = [
                    e.get("event_ticker", "") for e in all_events
                    if e.get("event_ticker") and (
                        "UPDOWN" in (e.get("event_ticker") or "").upper()
                        or (e.get("event_ticker") or "").upper().endswith("15M")
                        or (e.get("event_ticker") or "").upper().endswith("D")
                        or "KXBTCD" in (e.get("event_ticker") or "").upper()
                        or "KXETH15M" in (e.get("event_ticker") or "").upper()
                    )
                ]
                for et in fallback_events[:25]:
                    try:
                        m_batch = await self.client.get_event_markets_all(et)
                        for cm in m_batch:
                            unique_ticker_map[cm.ticker] = cm
                        if m_batch:
                            logger.info("  Discovered crypto event: %s (%d markets)", et, len(m_batch))
                    except Exception:
                        pass
                markets = list(unique_ticker_map.values())
            # Proactive: try product patterns (15m + hourly) in case API /events doesn't list them
            has_updown = any(self._is_tier0_updown(m.ticker) for m in markets)
            has_hourly = any(self._is_tier1_hourly(m.ticker) for m in markets)
            if not has_updown or not has_hourly:
                try_tickers = (
                    "KXUPDOWN", "KXUPDOWN-26", "KXUPDOWN-27", "KXUPDOWN-BTC", "KXUPDOWN-ETH",
                    "KXBTC15M", "KXETH15M", "KXSOL15M", "KXBTCD", "KXETHD",
                )
                for try_ticker in try_tickers:
                    try:
                        m_batch = await self.client.get_event_markets_all(try_ticker)
                        if m_batch:
                            for cm in m_batch:
                                unique_ticker_map[cm.ticker] = cm
                            logger.info("  Discovered via event_ticker=%s: %d markets", try_ticker, len(m_batch))
                    except Exception:
                        pass
                markets = list(unique_ticker_map.values())
            updown_count_raw = sum(1 for m in markets if self._is_tier0_updown(m.ticker))
            if updown_count_raw > 0:
                logger.info("  Tier 0 (15m) raw markets: %d", updown_count_raw)
            all_tickers = [m.ticker for m in markets]
            crypto_count = sum(1 for t in all_tickers if self._is_crypto_market(unique_ticker_map[t]))
            logger.info(f"  Markets ready: {len(markets)} (including {crypto_count} discovered crypto markets)")
        except Exception as exc:
            logger.error("Failed to fetch markets: %s", exc)
            return 0

        # ── Time-Horizon Priority: Tiered Discovery (15m > 1h > 1d > 1w) ──────
        open_tickers = self.owned_tickers
        filtered_all: list[Market] = self._filter_markets(markets, positions, balance_cents)

        tiered = self._build_tiered_candidates(filtered_all)
        tier0, tier1, tier2, tier3 = tiered[0], tiered[1], tiered[2], tiered[3]
        # Hourly multi-strike: Groq-scan all strikes per event, keep top 3 by edge per event
        tier1_hourly = [m for m in tier1 if self._is_tier1_hourly(m.ticker)]
        tier1_other = [m for m in tier1 if not self._is_tier1_hourly(m.ticker)]
        if tier1_hourly:
            tier1_selected = await self._select_top_hourly_strikes_by_edge(tier1_hourly, top_per_event=3)
            tier1 = tier1_selected + tier1_other
            tier1.sort(key=lambda m: (m.close_time or "9999", -(getattr(m, "open_interest", 0) or 0)))
        # Cap Tier 1 at 20 best candidates (sorted soonest-close first) so a cycle doesn't take hours
        TIER1_MAX_PER_CYCLE = 20
        if len(tier1) > TIER1_MAX_PER_CYCLE:
            logger.info("  Tier 1: capping at %d/%d (soonest-close first)", TIER1_MAX_PER_CYCLE, len(tier1))
            tier1 = tier1[:TIER1_MAX_PER_CYCLE]
        has_speed_priority = len(tier0) > 0 or len(tier1) > 0
        self._had_speed_priority_this_cycle = has_speed_priority  # used to cap sleep to 10s for Tier 0 refresh
        if has_speed_priority:
            msg = "🚀 SPEED PRIORITY: 15m/1h candidates moved to head of queue."
            print(msg)
            self._save_speed_priority_to_disk(msg)
        logger.info(
            "  Tiered candidates: Tier0(15m)=%d Tier1(1h)=%d Tier2(48h)=%d Tier3(weekly)=%d",
            len(tier0), len(tier1), len(tier2), len(tier3),
        )
        if len(tier2) == 0 and len(tier3) > 0:
            logger.info("  Tier 2 (daily): none — no markets close in the next 48h (only weekly in pool).")
        if len(tier0) == 0:
            updown_in_filtered = sum(1 for m in filtered_all if self._is_tier0_updown(m.ticker))
            if updown_in_filtered > 0:
                logger.info(
                    "  Tier 0 (15m): %d UPDOWN in pool but excluded by 2-min freshness (need ≥2 min to close).",
                    updown_in_filtered,
                )
            elif len(tier1) + len(tier2) > 0:
                logger.info(
                    "  Tier 0 (15m): none — this exchange may not list KXUPDOWN 15-min markets (only hourly/daily)."
                )

        # Arbitrage candidates (exclude crypto to avoid double-processing)
        # Pre-filter arb candidates using market-level data before hitting the orderbook API.
        # Only probe markets where the quoted spread already hints at a possible arb:
        #   yes_ask + (100 - yes_bid) <= 99  →  potential arb on market prices alone.
        # Cap at 150 candidates to avoid rate-limit cascades from 2000+ concurrent OB requests.
        _ARB_MAX_CANDIDATES = 150
        arb_candidates = [
            m for m in markets
            if m.status in ("open", "active")
            and m.ticker not in open_tickers
            and m.yes_bid > 0 and m.yes_ask > 0
            and (m.yes_ask + (100 - m.yes_bid)) <= 99
        ][:_ARB_MAX_CANDIDATES]

        # ── Portfolio Partitioning (80/20 Split) ─────────────────────────────
        crypto_chest      = int(balance_cents * config.CRYPTO_ALLOCATION_PCT)
        traditional_chest = int(balance_cents * config.TRADITIONAL_ALLOCATION_PCT)

        # ── Cycle Dashboard (status table after discovery) ────────────────────
        drawdown_pct = (
            (self._initial_balance - total_equity_cents) / self._initial_balance * 100.0
            if self._initial_balance and self._initial_balance > 0
            else 0.0
        )
        fast_text = "ACTIVE (Checking every 30s)" if getattr(self, "_fast_path_next_cycle", False) else "60s cycle (30s when crypto traded)"
        box_w = 60
        total_candidates = len(tier0) + len(tier1) + len(tier2) + len(tier3)
        print()
        print("┌" + "─" * (box_w - 2) + "┐")
        print("│" + f" CYCLE #{self._cycle} DASHBOARD ".center(box_w - 2) + "│")
        print("├" + "─" * (box_w - 2) + "┤")
        equity_str = f"${total_equity_cents/100:,.2f}" if position_value_cents else f"${balance_cents/100:,.2f}"
        print(f"│ 💰 EQUITY: {equity_str}  CASH: ${balance_cents/100:,.2f}  🛡️ DD: {drawdown_pct:.1f}%".ljust(box_w - 1) + "│")
        print(f"│ ⚡ Tier0(15m)={len(tier0)} Tier1(1h)={len(tier1)} Tier2(48h)={len(tier2)} Tier3(w)={len(tier3)}".ljust(box_w - 1) + "│")
        print(f"│ 🏛️ CANDIDATES: {total_candidates} total (speed-priority at head)".ljust(box_w - 1) + "│")
        print(f"│ 🕒 FAST PATH: {fast_text}".ljust(box_w - 1) + "│")
        print("└" + "─" * (box_w - 2) + "┘")
        print()

        # Sleep-window multiplier: 2x contract limits between 2–6 AM EST
        _sleep_mult = self._sleep_window_multiplier()
        if _sleep_mult > 1.0:
            logger.info("  🌙 SLEEP WINDOW (2–6 AM EST): contract limits 2× (%.0fx)", _sleep_mult)
        eval_batch_size = 10
        eval_batch_sleep_secs = 5.0
        updown_budget = int(crypto_chest * config.UPDOWN_RESERVE_PCT)
        rest_crypto_budget = crypto_chest - updown_budget

        # ── PHASE 0 (early): Kalshi ↔ Polymarket US — simulation only (see arb_agent.py)
        # Prefer Tier 0+1 queue; if empty (common on EC2 when no 15m/1h names), use capped Tier 2+3 pool.
        _poly_pool_max = 24
        _cross_venue_candidates = list(tier0) + list(tier1)
        if not _cross_venue_candidates:
            _cross_venue_candidates = list(tier2[:_poly_pool_max]) + list(tier3[:_poly_pool_max])
        await self._run_polymarket_cross_arb_phase(_cross_venue_candidates)

        # Build a lightweight Polymarket mid cache (YES mid cents) for math-sniper fast-path.
        # This is best-effort and only for explicitly mapped tickers (no public-search).
        self._poly_mid_cache_cents = {}
        try:
            from arb_agent import get_kalshi_polymarket_map
            from polymarket_api import PolymarketAPI

            manual = get_kalshi_polymarket_map()
            api = PolymarketAPI()

            async def _poly_mid_yes_cents_for_ticker(ticker: str) -> tuple[str, Optional[float]]:
                ent = manual.get(ticker) or manual.get((ticker or "").upper())
                if not isinstance(ent, dict):
                    return (ticker, None)
                slug = str(ent.get("slug") or ent.get("poly_slug") or "").strip()
                mid = str(ent.get("gamma_market_id") or ent.get("gamma_id") or "").strip()
                g = await (api.gamma_market_by_slug(slug) if slug else api.gamma_market_by_numeric_id(mid))
                if not g and slug:
                    # Fallback: if a user-provided slug is slightly off, try Gamma public-search without
                    # ever invoking LLMs or writing mappings server-side. Prefer exact slug match.
                    t_up = (ticker or "").upper()
                    if t_up.startswith("KXBTC") and "MAR31" in t_up:
                        q = "bitcoin above on march 31"
                    elif t_up.startswith("KXETH") and "MAR31" in t_up:
                        q = "ethereum above on march 31"
                    else:
                        q = slug.replace("-", " ")
                    try:
                        rows = await api.gamma_public_search(q, limit_per_type=10)
                    except Exception:
                        rows = []
                    exact = None
                    for r in rows:
                        if str(r.get("slug") or "").strip() == slug:
                            exact = r
                            break
                    # If no exact match, try to pick the closest strike (BTC/ETH "above" ladders).
                    if exact is None and rows:
                        import re

                        def _parse_kalshi_strike_usd(t: str) -> Optional[float]:
                            # Example: ...-8500000 → $85,000.00
                            try:
                                last = (t or "").split("-")[-1]
                                raw = float(last)
                                return raw / 100.0
                            except Exception:
                                return None

                        def _parse_poly_strike_usd(question: str) -> Optional[float]:
                            m = re.search(r"\$([0-9][0-9,]+)", question or "")
                            if not m:
                                return None
                            try:
                                return float(m.group(1).replace(",", ""))
                            except Exception:
                                return None

                        k_strike = _parse_kalshi_strike_usd(ticker)
                        best = None
                        best_d = 1e18
                        if k_strike is not None:
                            for r in rows:
                                ps = _parse_poly_strike_usd(str(r.get("question") or ""))
                                if ps is None:
                                    continue
                                d = abs(ps - k_strike)
                                if d < best_d:
                                    best_d = d
                                    best = r
                        g = best or rows[0]
                    else:
                        g = exact or (rows[0] if rows else None)
                pair = api.gamma_market_to_pair(g or {}) if isinstance(g, dict) else None
                if not pair:
                    return (ticker, None)
                y, _n = await api.fetch_both_sides(pair.yes_token_id, pair.no_token_id)
                if y.best_bid is not None and y.best_ask is not None:
                    m = 0.5 * (float(y.best_bid) + float(y.best_ask))
                else:
                    m = float(y.best_ask if y.best_ask is not None else (y.best_bid or 0.0))
                return (ticker, m * 100.0)

            # Prefer explicitly mapped tickers that are actually in our current tier pools.
            pool = {m.ticker for m in (tier0 + tier1 + tier2[:_poly_pool_max] + tier3[:_poly_pool_max])}
            mapped = [t for t in (manual.keys() if isinstance(manual, dict) else []) if t in pool]
            # Fallback: keep the previous "top K candidates" behavior.
            tickers = mapped[:20] if mapped else [m.ticker for m in _cross_venue_candidates[: max(1, int(getattr(config, "POLY_ARB_TOP_KALSHI", 5)))]]
            mids = await asyncio.gather(*[_poly_mid_yes_cents_for_ticker(t) for t in tickers])
            for t, v in mids:
                if v is not None:
                    self._poly_mid_cache_cents[t] = float(v)
        except Exception:
            self._poly_mid_cache_cents = {}

        def _budget_for(market: Market, tier: int) -> int:
            """Crypto tiers 0/1 use crypto chest; Tier 2/3: crypto→crypto_chest, else traditional_chest."""
            is_crypto = self._is_crypto_market(market)
            if tier in (0, 1) or is_crypto:
                return updown_budget if self._is_tier0_updown(market.ticker) else rest_crypto_budget
            return traditional_chest

        def _clip_contract_cap(price_cents: int, budget_cents: int) -> int:
            """
            Dollar-based clip sizing:
              contracts_to_buy = floor(MAX_BET_SIZE_USD / contract_price_usd)
            Returned as a max-contracts cap (also bounded by available budget).
            """
            px = int(price_cents or 0)
            if px <= 0 or px >= 100:
                return int(10 * _sleep_mult)
            max_usd = float(getattr(config, "MAX_BET_SIZE_USD", config.MAX_SINGLE_ORDER_USD))
            target = int((max_usd * 100.0) // float(px))  # cents math
            afford = int(budget_cents // px) if budget_cents > 0 else target
            return max(1, min(max(target, int(10 * _sleep_mult)), max(1, afford)))

        MAX_TRADES_PER_SERIES_PER_CYCLE = 3  # Allow up to 3 hourly/daily per series so we trade more than weekly
        async def _math_first_fast_path(market: Market, tier: int, budget: int):
            """
            Pre-batch math check so mapped crypto arbs can execute before we queue any LLM work.
            Returns an order dict when it executed, else None.
            """
            try:
                from agents import ConsensusResult, get_quantitative_edge

                poly_cache = getattr(self, "_poly_mid_cache_cents", {}) or {}
                poly_mid_cents = poly_cache.get(market.ticker)
                if poly_mid_cents is None:
                    return None

                kalshi_mid_cents = 0.5 * (float(market.yes_bid) + float(market.yes_ask))
                math_res = get_quantitative_edge(market.ticker, kalshi_mid_cents, float(poly_mid_cents))
                if not (math_res and math_res.get("action") == "EXECUTE"):
                    return None

                # Accept either new-style {"side":"YES"/"NO"} or legacy {"recommended_side":"yes"/"no"}.
                side = str(math_res.get("recommended_side") or "").strip().lower()
                if side not in ("yes", "no"):
                    side = "yes" if str(math_res.get("side") or "").upper().strip() == "YES" else "no"

                action = "buy_yes" if side == "yes" else "buy_no"
                rec_price = market.yes_ask if side == "yes" else (100 - market.yes_bid)
                consensus = ConsensusResult(
                    ticker=market.ticker,
                    action=action,
                    consensus_score=1.0,
                    agent_scores={"math_edge_cents": float(math_res.get("edge_cents") or 0.0)},
                    agent_reasoning={"math": str(math_res.get("reasoning") or "")[:240]},
                    recommended_side=side,
                    recommended_price=int(rec_price),
                    inference_source="MATH_SNIPER",
                    decision_tag="[MATH-SNIPER]",
                    validator="math",
                    gemini_score=None,
                    claude_score=None,
                    judgment_size_multiplier=1.0,
                )
                # MATH-SNIPER bypasses Kelly: fixed dollar clip -> contracts = floor(clip_usd / price_usd).
                px = int(rec_price)
                if px <= 0:
                    return None
                max_usd = float(getattr(config, "MAX_BET_SIZE_USD", config.MAX_SINGLE_ORDER_USD))
                target_contracts = int((max_usd * 100.0) // float(px))
                contracts = max(1, min(int(target_contracts), int(max(0, budget) // px)))
                sizing = PositionSizing(
                    ticker=market.ticker,
                    side=side,
                    contracts=contracts,
                    price_cents=px,
                    estimated_cost=contracts * px,
                    kelly_fraction=0.0,
                    edge=float(math_res.get("edge_cents", 0.0) or 0.0) / 100.0,
                    valid=True,
                    reason="MATH-SNIPER fixed clip sizing",
                )
                return await self._execute_order(
                    market,
                    consensus,
                    sizing,
                    sig_id=self.db.log_signal(
                        ticker=market.ticker,
                        market_title=market.title,
                        action=consensus.action,
                        consensus_score=1.0,
                        agent_scores=consensus.agent_scores,
                        yes_bid=market.yes_bid,
                        yes_ask=market.yes_ask,
                        reasoning=consensus.agent_reasoning,
                        inference_source="MATH_SNIPER",
                    ),
                    crypto_chest_cents=crypto_chest if tier in (0, 1) else None,
                    eval_start_time=time.perf_counter(),
                    brain_thinking_started_at=None,
                    is_fast_path=True,
                )
            except Exception:
                return None
        async def _safe_evaluate(market: Market, tier: int, budget: int):
            # Hard wallet-drain stop: if daily AI budget is exceeded, skip any path that would call models.
            # Math-sniper can still execute (see below) because it bypasses AI entirely.
            series = market.ticker.split('-')[0]
            if self._series_bought_this_cycle.get(series, 0) >= MAX_TRADES_PER_SERIES_PER_CYCLE:
                if series not in self._series_diversity_skip_logged:
                    self._series_diversity_skip_logged.add(series)
                    logger.info("  [SKIP] Series %s: diversity limit (%d) reached this cycle — skipping rest", series, MAX_TRADES_PER_SERIES_PER_CYCLE)
                else:
                    logger.debug("  [SKIP] Series %s diversity limit", series)
                return None
            if market.ticker in self.owned_tickers:
                return None
            try:
                # ── V4 Quantitative Fast-Path (MATH-SNIPER) ─────────────────────
                # If we have a Polymarket mid cached for this ticker, run pure math first.
                try:
                    from agents import get_quantitative_edge
                    poly_mid_cents = None
                    poly_cache = getattr(self, "_poly_mid_cache_cents", {}) or {}
                    poly_mid_cents = poly_cache.get(market.ticker)
                    if poly_mid_cents is not None:
                        kalshi_mid_cents = 0.5 * (float(market.yes_bid) + float(market.yes_ask))
                        math_res = get_quantitative_edge(market.ticker, kalshi_mid_cents, float(poly_mid_cents))
                        if math_res and math_res.get("action") == "EXECUTE":
                            from agents import ConsensusResult
                            # Math determines directional lean; execute as a standard buy_yes/buy_no.
                            side = str(math_res.get("recommended_side") or "yes")
                            action = "buy_yes" if side == "yes" else "buy_no"
                            rec_price = market.yes_ask if side == "yes" else (100 - market.yes_bid)
                            consensus = ConsensusResult(
                                ticker=market.ticker,
                                action=action,
                                consensus_score=1.0,
                                agent_scores={"math_edge_cents": float(math_res.get("edge_cents") or 0.0)},
                                agent_reasoning={"math": str(math_res.get("reasoning") or "")[:240]},
                                recommended_side=side,
                                recommended_price=int(rec_price),
                                inference_source="MATH_SNIPER",
                                decision_tag="[MATH-SNIPER]",
                                validator="math",
                                gemini_score=None,
                                claude_score=None,
                                judgment_size_multiplier=1.0,
                            )
                            px = int(rec_price)
                            if px <= 0:
                                return None
                            max_usd = float(getattr(config, "MAX_BET_SIZE_USD", config.MAX_SINGLE_ORDER_USD))
                            target_contracts = int((max_usd * 100.0) // float(px))
                            contracts = max(1, min(int(target_contracts), int(max(0, budget) // px)))
                            sizing = PositionSizing(
                                ticker=market.ticker,
                                side=side,
                                contracts=contracts,
                                price_cents=px,
                                estimated_cost=contracts * px,
                                kelly_fraction=0.0,
                                edge=float(math_res.get("edge_cents", 0.0) or 0.0) / 100.0,
                                valid=True,
                                reason="MATH-SNIPER fixed clip sizing",
                            )
                            if sizing and getattr(sizing, "valid", False):
                                # exec-delta start = now for true "submit freshness" tracking
                                return await self._execute_order(
                                    market,
                                    consensus,
                                    sizing,
                                    sig_id=self.db.log_signal(
                                        ticker=market.ticker,
                                        market_title=market.title,
                                        action=consensus.action,
                                        consensus_score=1.0,
                                        agent_scores=consensus.agent_scores,
                                        yes_bid=market.yes_bid,
                                        yes_ask=market.yes_ask,
                                        reasoning=consensus.agent_reasoning,
                                        inference_source="MATH_SNIPER",
                                    ),
                                    crypto_chest_cents=crypto_chest if tier in (0, 1) else None,
                                    eval_start_time=time.perf_counter(),
                                    brain_thinking_started_at=None,
                                    is_fast_path=True,
                                )
                except Exception:
                    pass

                ok_sentinel, sentinel_reason = self._sentinel_should_invoke_trinity(market, tier)
                if not ok_sentinel:
                    logger.info("  [SENTINEL] Skip Trinity %s — %s", market.ticker, sentinel_reason)
                    return None

                # If budget exceeded, do not call any models (skip non-math).
                if getattr(self, "_ai_budget_exceeded", False):
                    return None

                mult = config.CRYPTO_MAX_RISK_MULTIPLIER if self._is_crypto_market(market) else 1.0
                res = await self._evaluate_market(
                    market, budget,
                    max_contracts_override=int(1000 * _sleep_mult)
                    if tier in (0, 1)
                    else _clip_contract_cap(int(market.yes_ask or 0), int(budget)),
                    max_risk_multiplier=mult,
                    crypto_chest_cents=crypto_chest if tier in (0, 1) else None,
                    is_tier0_or_tier1=(tier in (0, 1)),
                    is_tier1_hourly=(tier == 1 and self._is_tier1_hourly(market.ticker)),
                )
                self._sentinel_after_eval_update_mid(market)
                return res
            except Exception as exc:
                logger.error("Evaluation error for %s: %s", market.ticker, exc)
                return None

        # ── Evaluate by tier: finish each tier before moving to next ───────────
        for tier_num, candidates in [(0, tier0), (1, tier1)]:
            if not candidates:
                continue
            _max_eval01 = {0: config.MAX_EVAL_TIER0, 1: config.MAX_EVAL_TIER1}.get(tier_num, 10)
            if len(candidates) > _max_eval01:
                candidates.sort(key=lambda m: (m.close_time or "9999", -(getattr(m, "open_interest", 0) or 0)))
                candidates = candidates[:_max_eval01]
                logger.info("  🔢 Tier %d: capped to top %d candidates", tier_num, _max_eval01)
            logger.info(
                "  ⚡ TIER %d: evaluating %d candidate(s) (each ~30-60s: AI + news + RTI)",
                tier_num, len(candidates),
            )
            tier_1_trades = 0
            for batch_start in range(0, len(candidates), eval_batch_size):
                batch = candidates[batch_start : batch_start + eval_batch_size]
                evaluated_tickers.extend([m.ticker for m in batch])
                asyncio.ensure_future(self.client.stream.subscribe([m.ticker for m in batch]))
                # Parallel Scout/eval: run up to 10 candidates concurrently to shrink cycle thinking time.
                # NOTE: results are applied in-order so side effects (counters, budgets) remain deterministic.
                _tasks = []
                for m in batch[:10]:
                    budget = _budget_for(m, tier_num)
                    # 1) Math path first (instant / $0)
                    fast = await _math_first_fast_path(m, tier_num, budget)
                    if fast is not None:
                        # Keep gather non-empty but avoid cross-loop futures.
                        async def _done(r=fast):
                            return r
                        _tasks.append(_done())
                        continue
                    # 2) Otherwise queue normal evaluation (parallel AI inside)
                    _tasks.append(_safe_evaluate(m, tier_num, budget))
                results = await asyncio.gather(*_tasks)
                any_live_trade = False
                for m, res in zip(batch[:10], results):
                    if res and not res.get("skipped_observation"):
                        orders_placed += 1
                        if tier_num == 1:
                            tier_1_trades += 1
                        self._crypto_traded_this_cycle = True
                        series = m.ticker.split('-')[0]
                        self._series_bought_this_cycle[series] = self._series_bought_this_cycle.get(series, 0) + 1
                        any_live_trade = any_live_trade or (not bool(res.get("paper", config.PAPER_TRADING)))
                # Re-pull balance once after the parallel batch if we traded live (budget source of truth).
                if any_live_trade and not config.PAPER_TRADING:
                    try:
                        balance_cents = await self.client.get_balance()
                        crypto_chest = int(balance_cents * config.CRYPTO_ALLOCATION_PCT)
                        updown_budget = int(crypto_chest * config.UPDOWN_RESERVE_PCT)
                        rest_crypto_budget = crypto_chest - updown_budget
                    except Exception:
                        break
                done = min(batch_start + eval_batch_size, len(candidates))
                if tier_num == 1 and len(candidates) > 0:
                    logger.info("  ⚡ TIER 1 progress: %d/%d evaluated, %d trade(s) so far", done, len(candidates), tier_1_trades)
                if batch_start + eval_batch_size < len(candidates) and self._running:
                    # With parallel eval, keep inter-batch sleep minimal to reduce end-to-end cycle time.
                    await asyncio.sleep(min(0.25, eval_batch_sleep_secs))

        # After Tier 0 + Tier 1: if Crypto War Chest used up, skip Tiers 2 and 3 entirely this cycle
        skip_tiers_2_3 = False
        if not config.PAPER_TRADING:
            try:
                balance_cents = await self.client.get_balance()
            except Exception:
                pass
        crypto_chest_remaining = int(balance_cents * config.CRYPTO_ALLOCATION_PCT)
        if crypto_chest_remaining <= self.CRYPTO_CHEST_USED_UP_THRESHOLD_CENTS:
            logger.info(
                "  🛡️ Crypto War Chest used up ($%.2f remaining) — skipping Tiers 2 & 3 this cycle.",
                crypto_chest_remaining / 100,
            )
            skip_tiers_2_3 = True

        # ── PHASE 0: ARBITRAGE SNIPER (Risk-Free) ─────────────────────────────
        async def _probe_arb(m: Market):
            try:
                ob = await self.client.get_orderbook(m.ticker)
                if not ob: return None
                ya, yb = ob.best_ask, ob.best_bid
                if not ya or not yb: return None

                ya_size = ob.yes_asks[0][1] if ob.yes_asks else 0
                yb_size = ob.yes_bids[0][1] if ob.yes_bids else 0

                na = 100 - yb
                if (ya + na) < 99:
                    # (market, yes_ask, no_ask, profit_per_set, available_liquidity)
                    return (m, ya, na, 100 - (ya + na), min(ya_size, yb_size))
            except Exception as _arb_exc:
                logger.debug("Arb probe failed for %s: %s", m.ticker, _arb_exc)
            return None

        logger.info("  🔍 PHASE 0 (intra-Kalshi): Scanning %d markets for arbitrage...", len(arb_candidates))
        arb_probes = await asyncio.gather(*[_probe_arb(m) for m in arb_candidates])
        arb_hits = [r for r in arb_probes if r]
        
        if arb_hits:
            logger.info("  💎 PHASE 0: %d arbitrage opportunity(ies) found!", len(arb_hits))
            for (m, ya, na, prof, liquidity) in arb_hits:
                await self._execute_arbitrage(m, ya, na, prof, balance_cents, liquidity_limit=liquidity)
                orders_placed += 1
            
            # PRIORITY EXECUTION: If arb was hit, stop all other scans
            logger.info("  🛑 Arbitrage executed — halting cycle to prioritize risk-free gains.")
            self.db.update_daily_balance(balance_cents)
            return orders_placed

        # ── Tiers 2 & 3 (Daily / Weekly): run always; when crypto used up, traditional-only ──
        tier2_run = tier2 if not skip_tiers_2_3 else [m for m in tier2 if not self._is_crypto_market(m)]
        tier3_run = tier3 if not skip_tiers_2_3 else [m for m in tier3 if not self._is_crypto_market(m)]
        if skip_tiers_2_3 and (tier2_run or tier3_run):
            logger.info(
                "  🛡️ Crypto used up — Tiers 2 & 3: traditional only (%d + %d candidates)",
                len(tier2_run), len(tier3_run),
            )
        if tier2_run or tier3_run:
            try:
                balance_cents = await self.client.get_balance()
                crypto_chest = int(balance_cents * config.CRYPTO_ALLOCATION_PCT)
                traditional_chest = int(balance_cents * config.TRADITIONAL_ALLOCATION_PCT)
                updown_budget = int(crypto_chest * config.UPDOWN_RESERVE_PCT)
                rest_crypto_budget = crypto_chest - updown_budget
            except Exception:
                pass
            for tier_num, candidates in [(2, tier2_run), (3, tier3_run)]:
                if not candidates:
                    continue
                # Hard cap per tier to control AI API spend and cycle time.
                _max_eval = {2: config.MAX_EVAL_TIER2, 3: config.MAX_EVAL_TIER3}.get(tier_num, 25)
                if len(candidates) > _max_eval:
                    # Prioritise: (1) soonest close, (2) highest open interest, (3) tightest spread
                    candidates.sort(key=lambda m: (
                        m.close_time or "9999",
                        -(getattr(m, "open_interest", 0) or 0),
                        (m.yes_ask - m.yes_bid),
                    ))
                    candidates = candidates[:_max_eval]
                    logger.info("  🔢 Tier %d: capped to top %d candidates by close-time + liquidity", tier_num, _max_eval)
                logger.info("  🏛️ TIER %d: evaluating %d candidate(s)", tier_num, len(candidates))
                for batch_start in range(0, len(candidates), eval_batch_size):
                    batch = candidates[batch_start : batch_start + eval_batch_size]
                    evaluated_tickers.extend([m.ticker for m in batch])
                    asyncio.ensure_future(self.client.stream.subscribe([m.ticker for m in batch]))
                    _tasks = []
                    for m in batch[:10]:
                        budget = _budget_for(m, tier_num)
                        _tasks.append(_safe_evaluate(m, tier_num, budget))
                    results = await asyncio.gather(*_tasks)
                    any_live_trade = False
                    for m, res in zip(batch[:10], results):
                        if res and not res.get("skipped_observation"):
                            orders_placed += 1
                            if self._is_crypto_market(m):
                                self._crypto_traded_this_cycle = True
                            series = m.ticker.split('-')[0]
                            self._series_bought_this_cycle[series] = self._series_bought_this_cycle.get(series, 0) + 1
                            any_live_trade = any_live_trade or (not bool(res.get("paper", config.PAPER_TRADING)))
                    if any_live_trade and not config.PAPER_TRADING:
                        try:
                            balance_cents = await self.client.get_balance()
                            crypto_chest = int(balance_cents * config.CRYPTO_ALLOCATION_PCT)
                            traditional_chest = int(balance_cents * config.TRADITIONAL_ALLOCATION_PCT)
                            updown_budget = int(crypto_chest * config.UPDOWN_RESERVE_PCT)
                            rest_crypto_budget = crypto_chest - updown_budget
                        except Exception:
                            break
                    if batch_start + eval_batch_size < len(candidates) and self._running:
                        await asyncio.sleep(min(0.25, eval_batch_sleep_secs))

        self._last_eval_candidates = tier0 + tier1 + tier2 + tier3
        self.db.update_daily_balance(balance_cents)
        self._write_daily_pnl_risk_summary()
        logger.info("  Cycle #%d done — %d order(s) placed", self._cycle, orders_placed)
        return orders_placed

    def _write_daily_pnl_risk_summary(self) -> None:
        """
        At most once per UTC day, write a concise PnL + risk summary to the log.

        Includes:
          - PnL
          - trades, wins, losses, win rate
          - average edge
          - max drawdown over the configured window
        """
        try:
            summary = self.db.get_daily_pnl_risk_summary(days=30)
        except Exception as exc:
            logger.debug("Could not fetch daily PnL/risk summary: %s", exc)
            return

        rows = summary.get("rows") or []
        if not rows:
            return

        today_row = rows[-1]
        today = today_row.get("date")
        if not today:
            return

        if self._last_daily_summary_date == today:
            return
        self._last_daily_summary_date = today

        pnl = today_row.get("pnl_dollars", 0.0)
        trades = today_row.get("trades", 0)
        wins = today_row.get("wins", 0)
        losses = today_row.get("losses", 0)
        win_rate = today_row.get("win_rate", 0.0) * 100.0
        avg_edge = today_row.get("avg_edge")
        max_dd = summary.get("max_drawdown_dollars", 0.0)
        max_dd_pct = summary.get("max_drawdown_pct", 0.0)

        edge_str = f"{avg_edge*100:.2f}%%" if avg_edge is not None else "n/a"

        logger.info(
            "📊 Daily PnL/Risk (%s, UTC) — PnL=$%.2f, trades=%d, wins=%d, losses=%d, win_rate=%.1f%%, avg_edge=%s, max_drawdown=$%.2f (%.1f%%)",
            today,
            pnl,
            trades,
            wins,
            losses,
            win_rate,
            edge_str,
            max_dd,
            max_dd_pct,
        )

    # ── Health-check HTTP server (Task 3b) ────────────────────────────────────

    async def _run_health_server(self) -> None:
        """
        Lightweight aiohttp HTTP endpoint for external supervisors.

        GET /health
          200 OK          — last cycle completed within HEALTH_CHECK_STALE_SECS (120 s)
          500 UNHEALTHY   — no cycle in the stale window; Docker/UptimeRobot can restart

        Configure port via HEALTH_CHECK_PORT env var (default: 8080).
        """
        from aiohttp import web as _web

        async def _handler(request):
            secs_since = time.monotonic() - getattr(self, "_last_cycle_completed_at", 0.0)
            stale      = config.HEALTH_CHECK_STALE_SECS
            is_healthy = secs_since <= stale

            api_health = get_api_health()

            payload = {
                "status":               "OK" if is_healthy else "UNHEALTHY",
                "cycle":                self._cycle,
                "last_cycle_secs_ago":  round(secs_since, 1),
                "stale_threshold_secs": stale,
                "running":              self._running,
                "paper_mode":           config.PAPER_TRADING,
                "risk_halted":          getattr(self, "_daily_loss_halted", False),
                "gemini":               api_health["gemini"],
                "groq":                 api_health["groq"],
                "openrouter":           api_health["openrouter"],
            }

            status_code = 200 if is_healthy else 500
            return _web.Response(
                status=status_code,
                content_type="application/json",
                text=json.dumps(payload, indent=2),
            )

        app = _web.Application()
        app.router.add_get("/health", _handler)
        app.router.add_get("/", _handler)   # root alias

        runner = _web.AppRunner(app)
        await runner.setup()
        # Bind health endpoint to loopback only to reduce exposed surface.
        site = _web.TCPSite(runner, "127.0.0.1", config.HEALTH_CHECK_PORT)
        try:
            await site.start()
            logger.info(
                "Health endpoint listening on http://127.0.0.1:%d/health",
                config.HEALTH_CHECK_PORT,
            )
            while self._running:
                await asyncio.sleep(5)
        finally:
            await runner.cleanup()
            logger.debug("Health server stopped.")

    def _maybe_write_bot_status_file(self, force: bool = False) -> None:
        """
        Write a tiny JSON status file for external one-second dashboards.

        Currently includes:
          - observation_only_active
          - observation_only_remaining_seconds
          - observation_only_remaining_minutes
        """
        try:
            now_mono = time.monotonic()
            if not force and (now_mono - self._last_status_write_mono) < self._status_write_interval_seconds:
                return

            self._last_status_write_mono = now_mono

            obs_remaining_secs = max(0.0, float(self._observation_only_until) - now_mono)
            obs_active = obs_remaining_secs > 0.0
            obs_remaining_mins = obs_remaining_secs / 60.0
            obs_end_epoch = time.time() + obs_remaining_secs

            payload = {
                "updated_at_epoch": time.time(),
                "observation_only_active": obs_active,
                "observation_only_remaining_seconds": obs_remaining_secs,
                "observation_only_remaining_minutes": obs_remaining_mins,
                "observation_only_end_epoch": obs_end_epoch if obs_active else 0.0,
            }

            self._bot_status_path.parent.mkdir(parents=True, exist_ok=True)
            self._bot_status_path.write_text(json.dumps(payload), encoding="utf-8")
        except Exception as exc:
            logger.debug("[RECOVERY] Could not write bot_status.json: %s", exc)

    async def _safe_to_resume_analyzer(self) -> bool:
        """
        Safe-to-resume analyzer (mirrors scripts/resume_trading.py):
          1) Kalshi REST responds with a valid get_balance
          2) Available RAM > 1.2GB

        Best-effort: any error => not safe.
        """
        try:
            import psutil  # local dependency
        except Exception:
            logger.warning("[RECOVERY] Safe-to-resume analyzer: psutil unavailable.")
            return False

        try:
            available_gb = psutil.virtual_memory().available / (1024 ** 3)
            if available_gb <= 1.2:
                return False
        except Exception:
            return False

        try:
            balance_cents = await self.client.get_balance()
            return isinstance(balance_cents, (int, float)) and balance_cents >= 0
        except Exception:
            return False

    async def _run_ghost_recovery(self) -> None:
        """
        Ghost Recovery (Task 3):
          - Check every 10 minutes.
          - If Observation Only is active AND it was caused by a Ghost event,
            then auto-resume after 30 minutes of consecutive "safe-to-resume"
            checks.
        """
        check_interval_secs = 600  # 10 minutes
        stability_required_secs = 1800  # 30 minutes

        while self._running:
            try:
                now_mono = time.monotonic()
                obs_remaining = float(self._observation_only_until) - now_mono
                obs_active = obs_remaining > 0.0

                if not obs_active or self._observation_only_reason != "ghost":
                    self._ghost_resume_ready_since = None
                else:
                    safe_now = await self._safe_to_resume_analyzer()
                    if safe_now:
                        if self._ghost_resume_ready_since is None:
                            self._ghost_resume_ready_since = now_mono
                        elif (now_mono - self._ghost_resume_ready_since) >= stability_required_secs:
                            logger.info("[RECOVERY] Network stable for 30m. Auto-resuming operations.")
                            self._observation_only_until = 0.0
                            self._observation_only_reason = None
                            self._ghost_resume_ready_since = None
                    else:
                        self._ghost_resume_ready_since = None
            except Exception as exc:
                logger.debug("[RECOVERY] Ghost recovery loop error: %s", exc)

            await asyncio.sleep(check_interval_secs)

    async def _run_daily_market_close_report_scheduler(self) -> None:
        """
        Fire the Market Close Report every day at 5 PM ET (21:00 UTC).
        Non-blocking: runs in background, sleeps until next 21:00 UTC then sends
        the report and resets the Gemini call counter.
        """
        while self._running:
            now_utc = datetime.now(timezone.utc)
            # Next 21:00 UTC (5 PM ET)
            next_21 = now_utc.replace(hour=21, minute=0, second=0, microsecond=0)
            if now_utc >= next_21:
                next_21 += timedelta(days=1)
            wait_secs = (next_21 - now_utc).total_seconds()
            logger.info(
                "  📋 Market Close Report next at 21:00 UTC (5 PM ET) — in %.1f hours",
                wait_secs / 3600.0,
            )
            try:
                await asyncio.sleep(wait_secs)
            except asyncio.CancelledError:
                break
            if not self._running:
                break
            try:
                data = self.db.get_market_close_report_data(last_hours=24.0)
                gemini_calls = get_gemini_calls_since_report()
                claude_balance = None if config.GEMINI_ONLY_MODE else (os.getenv("CLAUDE_CREDIT_BALANCE", "").strip() or None)
                available_cents = locked_cents = total_equity_cents = None
                daily_yield_pct = None
                try:
                    balance_cents = await self.client.get_balance()
                    positions = await self.client.get_positions()
                    active_positions = [p for p in positions if getattr(p, "position", 0) != 0]
                    available_cents = balance_cents
                    locked_cents = sum(
                        getattr(p, "market_exposure_cents", 0) or 0 for p in active_positions
                    )
                    total_equity_cents = available_cents + locked_cents
                    total_pnl_cents = data["total_pnl_cents"]
                    starting_daily_balance = total_equity_cents - total_pnl_cents
                    if starting_daily_balance and starting_daily_balance != 0:
                        daily_yield_pct = (total_pnl_cents / starting_daily_balance) * 100.0
                    else:
                        daily_yield_pct = 0.0 if total_pnl_cents == 0 else None
                except Exception as wallet_exc:
                    logger.debug("Wallet Watch fetch failed (report will omit): %s", wallet_exc)
                await self.alerts.alert_market_close_report(
                    total_pnl_cents=data["total_pnl_cents"],
                    total_trades=data["total_trades"],
                    avg_slippage_cents=data["avg_slippage_cents"],
                    avg_exec_delta_ms=data["avg_exec_delta_ms"],
                    best_trade_ticker=data["best_trade_ticker"],
                    worst_slippage_ticker=data["worst_slippage_ticker"],
                    claude_credit_balance=claude_balance,
                    gemini_calls_24h=gemini_calls,
                    available_cents=available_cents,
                    locked_cents=locked_cents,
                    total_equity_cents=total_equity_cents,
                    daily_yield_pct=daily_yield_pct,
                )
                if total_equity_cents is not None:
                    crossed, new_milestone = check_and_update_equity_milestone(total_equity_cents)
                    if crossed and new_milestone is not None:
                        await self.alerts.alert_equity_milestone(
                            total_equity_cents / 100.0, new_milestone
                        )
                        logger.info("  🎊 Equity milestone $%d reached and announced", new_milestone)
                reset_gemini_calls_since_report()
                logger.info("  📋 Market Close Report sent to Discord")
            except Exception as exc:
                logger.warning("Market Close Report failed: %s", exc)

    async def send_daily_recap(self) -> None:
        """Fetch Daily P&L Dashboard data and send to Discord (Wallet Watch + Performance + Resilience)."""
        try:
            data = await get_daily_pnl_dashboard_data(self.client, self.db)
            await self.alerts.alert_daily_recap(data)
            total_equity_cents = data.get("total_equity_cents")
            if total_equity_cents is not None:
                crossed, new_milestone = check_and_update_equity_milestone(total_equity_cents)
                if crossed and new_milestone is not None:
                    await self.alerts.alert_equity_milestone(
                        total_equity_cents / 100.0, new_milestone
                    )
                    logger.info("  🎊 Equity milestone $%d reached and announced", new_milestone)
            logger.info("  📊 Daily P&L Dashboard sent to Discord")
        except Exception as exc:
            logger.warning("Daily recap failed: %s", exc)

    async def _run_morning_report_scheduler(self) -> None:
        """
        Daily operational embed: balances, OpenRouter ping, Polymarket map count, uptime.
        Runs at MORNING_REPORT_HOUR_LOCAL in MORNING_REPORT_TIMEZONE (see config / .env).
        """
        if not getattr(config, "MORNING_REPORT_ENABLED", True):
            logger.info(
                "  ☀️ Morning report scheduler off (MORNING_REPORT_ENABLED=false)"
            )
            return
        loop = asyncio.get_running_loop()
        if self._main_loop is None:
            self._main_loop = loop
        elif loop is not self._main_loop:
            logger.warning(
                "Morning report scheduler loop mismatch detected; skipping scheduler on non-main loop"
            )
            return
        while self._running:
            try:
                wait = morning_report.seconds_until_next_morning_report()
                logger.info(
                    "  ☀️ Morning report next in %.2f h (local schedule)",
                    wait / 3600.0,
                )
                try:
                    await asyncio.sleep(wait)
                except asyncio.CancelledError:
                    break
                if not self._running:
                    break
                await morning_report.send_morning_report_safe(self)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Morning report scheduler error: %s", exc)
                await asyncio.sleep(300.0)

    async def _run_pnl_tracker_scheduler(self) -> None:
        """
        Daily / Weekly / Monthly equity P&L vs persisted anchors (data/pnl_state.json).
        Runs once immediately, then after each local midnight (PNL_REPORT_TIMEZONE).
        """
        if not getattr(config, "PNL_REPORT_ENABLED", True):
            logger.info("  📊 P&L tracker off (PNL_REPORT_ENABLED=false)")
            return
        while self._running:
            try:
                await pnl_tracker.check_and_close_pnl_periods(self)
                wait = pnl_tracker.seconds_until_next_local_midnight()
                logger.info(
                    "  📊 P&L next local-midnight check in %.2f h",
                    wait / 3600.0,
                )
                try:
                    await asyncio.sleep(wait)
                except asyncio.CancelledError:
                    break
                if not self._running:
                    break
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("P&L tracker scheduler error: %s", exc)
                await asyncio.sleep(300.0)

    async def _run_daily_recap_scheduler(self) -> None:
        """Fire the Daily P&L Dashboard every day at 9:00 AM ET (14:00 UTC)."""
        while self._running:
            now_utc = datetime.now(timezone.utc)
            next_09_et = now_utc.replace(hour=14, minute=0, second=0, microsecond=0)
            if now_utc >= next_09_et:
                next_09_et += timedelta(days=1)
            wait_secs = (next_09_et - now_utc).total_seconds()
            logger.info(
                "  📊 Daily P&L Dashboard next at 9:00 AM ET (14:00 UTC) — in %.1f hours",
                wait_secs / 3600.0,
            )
            try:
                await asyncio.sleep(wait_secs)
            except asyncio.CancelledError:
                break
            if not self._running:
                break
            await self.send_daily_recap()

    async def _log_portfolio_summary(self) -> None:
        """Print human-readable portfolio status to the log (every 5 min)."""
        try:
            balance_cents = await self.client.get_balance()
            positions = await self.client.get_positions()
            open_positions = [p for p in positions if getattr(p, "position", 0) != 0]
            n_open = len(open_positions)
            max_pos = config.MAX_OPEN_POSITIONS
            locked_cents = sum(
                getattr(p, "market_exposure_cents", 0) or 0 for p in open_positions
            )
            total_equity_cents = balance_cents + locked_cents
            crossed, new_milestone = check_and_update_equity_milestone(total_equity_cents)
            if crossed and new_milestone is not None:
                asyncio.create_task(
                    self.alerts.alert_equity_milestone(total_equity_cents / 100.0, new_milestone)
                )
                logger.info("  🎊 Equity milestone $%d reached and announced", new_milestone)

            btc_cents = sum(
                getattr(p, "market_exposure_cents", 0) or 0
                for p in open_positions if "BTC" in getattr(p, "ticker", "").upper()
            )
            eth_cents = sum(
                getattr(p, "market_exposure_cents", 0) or 0
                for p in open_positions if "ETH" in getattr(p, "ticker", "").upper()
            )

            last_candidates = getattr(self, "_last_eval_candidates", [])
            top_alpha = last_candidates[0].ticker if last_candidates else "—"

            logger.info(
                "💎 PORTFOLIO STATUS:\n"
                "- Balance: $%.2f\n"
                "- Open Positions: %d/%d\n"
                "- Bitcoin Exposure: $%.2f\n"
                "- Ethereum Exposure: $%.2f\n"
                "- Top Alpha Candidate: %s",
                balance_cents / 100, n_open, max_pos,
                btc_cents / 100, eth_cents / 100, top_alpha,
            )
        except Exception as exc:
            logger.debug("Portfolio summary failed: %s", exc)

    # ── Main loop ─────────────────────────────────────────────────────────────

    async def run(self, max_cycles: Optional[int] = None):
        """
        Start the bot's main loop.
        Runs until interrupted (Ctrl+C) or max_cycles reached.
        """
        self._running = True
        self._save_params_to_disk()

        # ── Process Heartbeat (zombie prevention) ─────────────────────────
        # Updates last_seen.txt every 60s so external tooling/you can detect
        # if the process stopped making progress.
        def _heartbeat_loop():
            while self._running:
                try:
                    self._last_seen_path.write_text(str(int(time.time())), encoding="utf-8")
                except Exception as exc:
                    logger.debug("[RECOVERY] Heartbeat write failed: %s", exc)
                time.sleep(self._heartbeat_interval_seconds)

        heartbeat_thread = threading.Thread(
            target=_heartbeat_loop,
            name="kalshibot-heartbeat",
            daemon=True,
        )
        heartbeat_thread.start()

        logger.info("[RECOVERY] Heartbeat thread started → %s", self._last_seen_path)

        if config.PAPER_TRADING:
            mode_text = "SIMULATED (No Real Money)"
            mode_color = "\033[96m" # Cyan
        else:
            mode_text = "REAL TRADING (Money at Risk!!)"
            mode_color = "\033[92m" # Bright Green
            
        env_text = "LIVE (Real-time Prices)" if config.KALSHI_ENV.upper() == "PROD" else config.KALSHI_ENV.upper()
        
        box_width = 54
        import config as _cfg
        _ver = getattr(_cfg, "VERSION", _cfg.__version__)
        logger.info("╔" + "═" * box_width + "╗")
        logger.info(
            "║ "
            + f"🚀 KalshiBot v{_ver} (Cloud-Pure) starting".ljust(box_width - 1)
            + "║"
        )
        logger.info(f"║ Execution   : {mode_color}{mode_text:<37}\033[0m║")
        logger.info(f"║ Market Data : {env_text:<37}║")
        if config.GEMINI_ONLY_MODE:
            _or = getattr(config, "OPENROUTER_TRINITY_PRIMARY", False) and getattr(
                config, "OPENROUTER_API_KEY", ""
            )
            _model = (
                f"OR_trinity=on scout={getattr(config, 'OPENROUTER_OR_EYE', '')} "
                f"gemini_eye={getattr(config, 'GEMINI_EYE_MODEL', '')} "
                f"brain={getattr(config, 'GEMINI_BRAIN_MODEL', config.GEMINI_FLASH_LITE_MODEL)}"
                if _or
                else (
                    f"eye={getattr(config, 'GEMINI_EYE_MODEL', '')} "
                    f"brain={config.GEMINI_FLASH_LITE_MODEL}"
                )
            )
        else:
            _model = config.CLAUDE_MODEL
        logger.info(f"║ Model       : {_model:<37}║")
        logger.info("╚" + "═" * box_width + "╝")

        logger.info(
            "🚀 KalshiBot v%s (Cloud-Pure) — direct egress; Gemini API siphon when OpenRouter errors.",
            _ver,
        )

        # ── Startup Discord notification ───────────────────────────────────────
        # Fires immediately on launch so you know exactly which version,
        # model, and environment went live — useful after a deploy or restart.
        try:
            from price_feed import price_feed_manager as _pfm
            _pf_symbols = getattr(_pfm, "symbols", [])
        except Exception:
            _pf_symbols = []
        _startup_model = (
            getattr(config, "GEMINI_BRAIN_MODEL", config.GEMINI_FLASH_LITE_MODEL)
            if config.GEMINI_ONLY_MODE
            else config.CLAUDE_MODEL
        )
        asyncio.create_task(
            self.alerts.alert_startup(
                version=_ver,
                mode=mode_text,
                model=_startup_model,
                kalshi_env=config.KALSHI_ENV,
                paper_trading=config.PAPER_TRADING,
                symbols=_pf_symbols or config.PRICE_FEED_SYMBOLS,
            )
        )

        # ── Fresh Start: print current positions (Open) and recent closed ─────
        try:
            positions = await self.client.get_positions()
            open_list = [p for p in positions if getattr(p, "position", 0) != 0]
            closed_list = self.db.get_recent_closed_trades(limit=20, paper=config.PAPER_TRADING)
            W = 72
            print("\n" + "═" * W)
            print("  📋 FRESH START — Current positions (Open) and recent closed")
            print("═" * W)
            if open_list:
                print(f"\n  OPEN POSITIONS ({len(open_list)}):")
                print("  " + "─" * (W - 2))
                for i, p in enumerate(open_list, 1):
                    pos = getattr(p, "position", 0)
                    side = "YES" if pos > 0 else "NO"
                    title = (getattr(p, "market_title", "") or "")[:44]
                    print(f"  {i:2}. {getattr(p, 'ticker', ''):<20} {side:3} {abs(pos):>6}  {title}")
                    print(f"      Status: Open")
                print("  " + "─" * (W - 2))
            else:
                print("\n  OPEN POSITIONS: none")
            if closed_list:
                print(f"\n  RECENT CLOSED ({len(closed_list)}):")
                print("  " + "─" * (W - 2))
                for i, row in enumerate(closed_list[:13], 1):
                    ticker = row.get("ticker", "")
                    side = row.get("side", "")
                    pnl = row.get("pnl") or row.get("pnl_cents") or 0
                    print(f"  {i:2}. {ticker:<20} {side:3}     PnL: ${pnl/100:+.2f}")
                    print(f"      Status: Closed")
                print("  " + "─" * (W - 2))
            print("═" * W + "\n")
        except Exception as exc:
            logger.debug("Fresh-start positions print failed: %s", exc)

        cycle_count = 0
        run_start_time = time.monotonic()
        last_portfolio_summary_time = run_start_time
        last_hourly_discord_time    = run_start_time
        last_tier_degraded_alert    = run_start_time  # prevents repeated alerts
        PORTFOLIO_SUMMARY_INTERVAL_SECS  = 300    # 5 minutes
        HOURLY_DISCORD_INTERVAL_SECS     = 3600   # 1 hour
        TIER_DEGRADED_THRESHOLD_SECS     = 600    # 10 minutes on Tier 2/3 → alert
        TIER_DEGRADED_RESEND_SECS        = 1800   # re-alert every 30 min if still degraded

        # Start WebSocket real-time feed (runs as background task)
        self._main_loop = asyncio.get_running_loop()
        try:
            self.client.stream.set_market_state_sink(_sentinel_market_state_sink)
        except Exception as exc:
            logger.debug("MARKET_STATE sink not attached: %s", exc)
        self.client.start_stream()
        # WebSocket watchdog is only enabled if WS was expected to be active.
        # (Some deployments are intentionally REST-only, where _ws_disabled=True.)
        try:
            self._ws_expected_on_start = not getattr(self.client.stream, "_ws_disabled", True)
        except Exception:
            self._ws_expected_on_start = False
        logger.info("[RECOVERY] WebSocket watchdog %s", "ENABLED" if self._ws_expected_on_start else "DISABLED (REST-only or unknown)")

        # Start HTTP health-check endpoint (background task, non-blocking)
        self._main_loop.create_task(self._run_health_server())
        self._main_loop.create_task(self._run_daily_market_close_report_scheduler())
        self._main_loop.create_task(self._run_daily_recap_scheduler())
        self._main_loop.create_task(self._run_morning_report_scheduler())
        self._main_loop.create_task(self._run_pnl_tracker_scheduler())
        asyncio.create_task(self.risk_guard.monitor())
        asyncio.create_task(self._run_ghost_recovery())

        # Boot-time hard sync: download open positions before Cycle #1.
        self.positions_synced = False
        try:
            ensure = getattr(self.client, "_ensure_session", None)
            if callable(ensure):
                await ensure()
            self.positions = await self.client.get_positions()
            self.positions_synced = True
            logger.info("[BOOTUP] Downloaded %d open positions from Kalshi.", len(self.positions))
        except Exception as exc:
            self.positions = []
            logger.warning("[BOOTUP] Portfolio sync failed: %s", exc)

        while self._running:
            if max_cycles and cycle_count >= max_cycles:
                break

            # Daily AI spend hard stop (OpenRouter+Gemini combined; cap from config.DAILY_AI_SPEND_CAP_USD)
            try:
                _ = self._daily_ai_spend.spend_today_usd
                if not self._daily_ai_spend.is_budget_exceeded():
                    self._budget_halt_sent = False
                    self._ai_budget_exceeded = False
                elif self._daily_ai_spend.is_budget_exceeded():
                    self._ai_budget_exceeded = True
                    if not self._budget_halt_sent:
                        self._budget_halt_sent = True
                        asyncio.create_task(self.alerts.alert_budget_limit_reached())
                    logger.warning(
                        "[BUDGET] Daily AI cap reached total=%.4f / %.2f USD "
                        "(OR=%.4f Gemini=%.4f). Non-math candidates will SKIP until reset (00:00 UTC).",
                        self._daily_ai_spend.spend_today_usd,
                        self._daily_ai_spend.cap_usd,
                        getattr(self._daily_ai_spend, "spend_openrouter_usd", 0.0),
                        getattr(self._daily_ai_spend, "spend_gemini_usd", 0.0),
                    )
            except Exception as exc:
                logger.debug("[BUDGET] spend check skipped: %s", exc)

            # External status file for dashboard / manual checks.
            self._maybe_write_bot_status_file()

            # ── Stall Detector ────────────────────────────────────────────
            # If we haven't completed a trading cycle in 5 minutes, assume
            # the process is "zombie" (e.g. LLM hung) and self-terminate
            # so PM2 can revive it.
            try:
                secs_since_cycle = time.monotonic() - getattr(self, "_last_cycle_completed_at", 0.0)
                if secs_since_cycle > self._stall_detector_seconds:
                    logger.error(
                        "[RECOVERY] Stall detected: last cycle completed %.0fs ago (>%.0fs). Exiting for PM2 restart.",
                        secs_since_cycle,
                        self._stall_detector_seconds,
                    )
                    self._running = False
                    os._exit(1)
            except Exception as exc:
                logger.debug("[RECOVERY] Stall detector check failed: %s", exc)

            # ── Manual resume signal (RiskGuard override) ────────────────
            try:
                if self._resume_signal_path.exists():
                    # Precision Sniper & RAM Optimization:
                    # If the file exists, immediately clear the lockout.
                    self._observation_only_until = 0.0
                    self._observation_only_reason = None
                    self._ghost_resume_ready_since = None
                    try:
                        self._resume_signal_path.unlink(missing_ok=True)
                    except Exception:
                        # Best-effort delete; stale file will be ignored later.
                        pass
                    logger.info("[RECOVERY] Manual resume signal detected. Ending observation period.")
            except Exception as exc:
                logger.debug("[RECOVERY] Resume signal check failed: %s", exc)
            
            start = time.monotonic()
            try:
                await self._run_cycle()
                self._last_cycle_completed_at = time.monotonic()  # /health staleness update
                setattr(self, "_last_cycle_error", None)  # clear on success
                # Intentional Kalshi REST fallback (_ws_disabled) is normal; do not
                # treat successful cycles as consecutive WS failures.
                self._consecutive_kalshi_connection_failures = 0
            except Exception as exc:
                # Thursday 3–5 AM ET maintenance: enter Wait state instead of alerting
                is_connection_error = isinstance(
                    exc, (ConnectionError, OSError)
                ) or "connect" in str(exc).lower() or "timeout" in str(exc).lower()
                if is_connection_error and _is_kalshi_maintenance_window():
                    logger.warning("[RECOVERY] Kalshi connection error during maintenance window; waiting then continuing: %s", exc)
                    self._consecutive_kalshi_connection_failures = 0
                    wait_secs = _secs_until_maintenance_end_utc()
                    logger.warning(
                        "  ⏸️ Kalshi maintenance window (Thu 3–5 AM ET) — waiting %.0fs until 5 AM ET (no Discord alert)",
                        wait_secs,
                    )
                    setattr(self, "_last_cycle_error", None)  # don't surface as error in hourly status
                    if wait_secs > 0 and self._running:
                        await asyncio.sleep(min(wait_secs, 300))  # cap single sleep at 5 min
                    continue
                # ── Connection Watchdog (Kalshi REST / WS failures) ─────────
                if is_connection_error:
                    self._consecutive_kalshi_connection_failures += 1
                    logger.warning(
                        "[RECOVERY] Kalshi connection failure #%d/%d: %s",
                        self._consecutive_kalshi_connection_failures,
                        self._max_consecutive_connection_failures,
                        str(exc)[:120],
                    )

                    if self._consecutive_kalshi_connection_failures >= self._max_consecutive_connection_failures:
                        # Exponential backoff before triggering a full PM2 restart.
                        for d in (1, 2, 4, 8):
                            logger.warning("[RECOVERY] Backing off %ds before PM2 restart (Kalshi failures)", d)
                            await asyncio.sleep(d)
                        logger.error("[RECOVERY] Kalshi failed %d times consecutively; exiting for PM2 restart.", self._max_consecutive_connection_failures)
                        self._running = False
                        os._exit(1)
                else:
                    self._consecutive_kalshi_connection_failures = 0

                logger.error("Cycle error (will retry): %s", exc, exc_info=True)
                setattr(self, "_last_cycle_error", str(exc)[:500])

            # Human-readable portfolio summary every 5 minutes
            if time.monotonic() - last_portfolio_summary_time >= PORTFOLIO_SUMMARY_INTERVAL_SECS:
                await self._log_portfolio_summary()
                last_portfolio_summary_time = time.monotonic()

            # Hourly: Discord status + primary health check (reset Gemini failover if OK)
            if time.monotonic() - last_hourly_discord_time >= HOURLY_DISCORD_INTERVAL_SECS:
                try:
                    await check_primary_health()
                except Exception as _ch:
                    logger.debug("check_primary_health: %s", _ch)
                try:
                    balance_cents = await self.client.get_balance()
                    positions = await self.client.get_positions()
                    open_positions = len([p for p in positions if getattr(p, "position", 0) != 0])
                    counts = self.db.get_counts_last_n_hours(hours=1.0)
                    slip_exec = self.db.get_slippage_and_exec_stats_last_24h()
                    api_health = get_api_health()
                    uptime_secs = time.monotonic() - run_start_time
                    uptime_hours = uptime_secs / 3600.0
                    await self.alerts.alert_hourly_status(
                        uptime_hours=uptime_hours,
                        cycle=self._cycle,
                        balance_cents=balance_cents,
                        signals_last_hour=counts["signals"],
                        orders_last_hour=counts["orders"],
                        orders_paper_last_hour=counts["orders_paper"],
                        open_positions=open_positions,
                        is_paper=config.PAPER_TRADING,
                        last_error=getattr(self, "_last_cycle_error", None),
                        avg_slippage_cents=slip_exec.get("avg_slippage_cents"),
                        avg_exec_delta_ms=slip_exec.get("avg_exec_delta_ms"),
                        api_health=api_health,
                    )
                    logger.info("  📤 Hourly status sent to Discord (uptime %.1fh, cycle %d)", uptime_hours, self._cycle)
                except Exception as _he:
                    logger.warning("Hourly Discord status failed: %s", _he)
                last_hourly_discord_time = time.monotonic()

            # ── Tier-2 prolonged alert ─────────────────────────────────────────
            # If the price feed has been on Tier 2 or 3 for > 10 minutes, fire a
            # Discord alert — this means Binance WS is dead, not just flapping.
            try:
                from price_feed import price_feed_manager as _pfm
                if _pfm.is_running and _pfm.active_tier.value > 1:
                    _secs_on_tier = _pfm.secs_on_current_tier()
                    _since_last_alert = time.monotonic() - last_tier_degraded_alert
                    if (_secs_on_tier > TIER_DEGRADED_THRESHOLD_SECS
                            and _since_last_alert > TIER_DEGRADED_RESEND_SECS):
                        asyncio.create_task(
                            self.alerts.alert_tier_degraded(
                                active_tier=_pfm.active_tier.value,
                                source_name=_pfm.active_source,
                                minutes_on_tier=_secs_on_tier / 60.0,
                            )
                        )
                        logger.warning(
                            "Price feed has been on Tier %d (%s) for %.0f min — alert sent.",
                            _pfm.active_tier.value, _pfm.active_source, _secs_on_tier / 60.0,
                        )
                        last_tier_degraded_alert = time.monotonic()
            except Exception:
                pass

            cycle_count += 1
            if max_cycles and cycle_count >= max_cycles:
                break

            # Wait for next cycle
            elapsed = time.monotonic() - start

            # ── Cycle sleep — hard cap at 60 s for 24/7 heartbeat ──────────────
            # Crypto fast-cycle: traded crypto this cycle → sleep only 30 s
            if self._crypto_traded_this_cycle:
                wait = max(0.0, 30.0 - elapsed)
                self._fast_path_next_cycle = True
                self._crypto_traded_this_cycle = False  # reset flag
                logger.info("  ⚡ CRYPTO FAST CYCLE — next cycle in %.1fs", wait)
            else:
                self._fast_path_next_cycle = False
                # Paper or live: clamp to [0, 60] — no rest period exceeds 60 s
                raw = max(0.0, float(config.SCAN_INTERVAL_SECONDS) - elapsed)
                wait = min(raw, 60.0)

            # ── Crypto Overdrive: never sleep > 45s when a crypto market is within 4h of expiry ─
            now_ts = int(datetime.now(timezone.utc).timestamp())
            overdrive_window_secs = config.CRYPTO_OVERDRIVE_HOURS * 3600
            last_candidates = getattr(self, "_last_eval_candidates", [])
            crypto_expiring_soon = any(
                any(prefix in getattr(m, "ticker", "").upper() for prefix in ["BTC", "ETH"])
                and (close_ts := iso8601_to_epoch(getattr(m, "close_time", None))) is not None
                and 0 < (close_ts - now_ts) <= overdrive_window_secs
                for m in last_candidates
            )
            if crypto_expiring_soon:
                max_overdrive_sleep = min(45, int(config.CRYPTO_OVERDRIVE_SLEEP_SECS))
                wait = min(wait, float(max_overdrive_sleep))
                logger.info("  ⚡ CRYPTO OVERDRIVE — sleep capped to %ds (crypto within 4h)", max_overdrive_sleep)

            # ── Tier 0 (15-min): refresh market list every 10s to catch new quarter-hour contracts ─
            if getattr(self, "_had_speed_priority_this_cycle", False):
                wait = min(wait, 10.0)
                logger.info("  ⏱️ Tier 0/1 speed priority — refresh in %.1fs to catch new 15m listings", wait)

            if wait > 0 and self._running:
                resume_at = datetime.now() + timedelta(seconds=wait)
                logger.info(
                    "  Sleeping %.1fs — next cycle at %s",
                    wait,
                    resume_at.strftime("%-I:%M:%S %p"),
                )
                await asyncio.sleep(wait)

        logger.info("Bot stopped after %d cycle(s)", cycle_count)
        self.db.print_summary()

    async def cleanup(self):
        """Force clean shutdown — drain SSL/networking stack before the event loop closes."""
        try:
            await self.client.close()
            await self.alerts.close()
            await asyncio.sleep(0.25)   # let SSL transports flush and release FDs
        except Exception as exc:
            logger.debug("Cleanup error (ignored): %s", exc)


# ─── Entry point ─────────────────────────────────────────────────────────────

# ─── Pre-flight API health check ─────────────────────────────────────────────

async def preflight_check() -> bool:
    """
    Full pre-flight: network diagnostics + API key verification.
    Prints a status table and returns True only if Kalshi + at least one AI are healthy.
    """
    import socket
    import statistics
    from google import genai
    from google.genai import types as genai_types

    W = 56  # table width

    def _bar(pct: float, width: int = 20) -> str:
        filled = int(pct * width)
        return "█" * filled + "░" * (width - filled)

    def _grade(ms: float) -> str:
        if ms < 50:   return "⚡ Excellent"
        if ms < 100:  return "✅ Good"
        if ms < 200:  return "⚠️  Fair"
        return "🐢 Poor"

    def _short_err(exc: Exception) -> str:
        """One-line human-readable error — strips verbose API JSON payloads."""
        s = str(exc)
        if "RESOURCE_EXHAUSTED" in s or "429" in s:
            return "429 Rate limit (quota exhausted)"
        if "UNAUTHORIZED" in s or "401" in s:
            return "401 Unauthorized — check API key"
        if "NOT_FOUND" in s or "404" in s:
            return "404 Not found — check model name"
        if "INVALID_ARGUMENT" in s or "400" in s:
            return "400 Bad request — check parameters"
        if "PERMISSION_DENIED" in s or "403" in s:
            return "403 Permission denied — check API key permissions"
        if "credit balance" in s.lower():
            return "Insufficient credits — top up at console.anthropic.com"
        first = s.split("\n")[0]
        return (first[:72] + "…") if len(first) > 72 else first

    _ver = getattr(config, "VERSION", config.__version__)
    print(f"[BOOT] Verified Version: {_ver}")
    print("\n" + "═" * W)
    print(f"  🛫  PRE-FLIGHT SYSTEMS CHECK  (🚀 KalshiBot v{_ver} (Cloud-Pure))")
    print("═" * W)

    # ── 0. Network Diagnostics ────────────────────────────────────────────────
    print("\n  📡 NETWORK DIAGNOSTICS")
    print("  " + "─" * (W - 4))

    _KALSHI_HOST = "api.elections.kalshi.com"
    _KALSHI_PORT = 443
    _PROBES = 5

    async def _tcp_ping_ms(host: str, port: int) -> float:
        """Single async TCP handshake RTT in milliseconds — never blocks event loop."""
        t0 = time.perf_counter()
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=(port == 443)),
            timeout=5.0,
        )
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return (time.perf_counter() - t0) * 1000

    # DNS resolution (sync, one-shot — just measures cold lookup)
    try:
        t0 = time.perf_counter()
        socket.getaddrinfo(_KALSHI_HOST, _KALSHI_PORT)
        dns_ms = (time.perf_counter() - t0) * 1000
        print(f"  DNS resolution     {dns_ms:>6.1f} ms   {_grade(dns_ms)}")
    except Exception as exc:
        print(f"  DNS resolution     ❌  {exc}")
        dns_ms = 9999

    # TCP probes — Kalshi only (AI stack = Gemini / Groq / OpenRouter / SiliconFlow)
    kalshi_tasks = [_tcp_ping_ms(_KALSHI_HOST, _KALSHI_PORT) for _ in range(_PROBES)]
    raw = await asyncio.gather(*kalshi_tasks, return_exceptions=True)
    kalshi_samples = [r for r in raw if isinstance(r, float)]

    if kalshi_samples:
        k_min  = min(kalshi_samples)
        k_avg  = statistics.mean(kalshi_samples)
        k_max  = max(kalshi_samples)
        k_jit  = statistics.stdev(kalshi_samples) if len(kalshi_samples) > 1 else 0
        print(f"  Kalshi latency     {k_avg:>6.1f} ms   {_grade(k_avg)}  (min {k_min:.0f} / max {k_max:.0f} / jitter {k_jit:.1f} ms)")
        print(f"  {'':19s}  [{_bar(min(k_avg / 300, 1.0))}] {k_avg:.0f} ms")
    else:
        print(f"  Kalshi latency     ❌  all {_PROBES} probes failed")
        k_avg = 9999

    # Overall network verdict
    # Loosened for testing/paper mode stability
    net_ok = k_avg < 1000 and dns_ms < 2000 and bool(kalshi_samples)
    if not kalshi_samples:
        net_verdict = "❌ Network UNREACHABLE — cannot reach Kalshi"
    elif k_avg >= 1000:
        net_verdict = "❌ Network UNSTABLE — latency too high (>1000 ms)"
    elif dns_ms >= 2000:
        net_verdict = "❌ Network UNSTABLE — DNS too slow (>2000 ms)"
    else:
        net_verdict = "✅ Network ready for trading"
    print(f"\n  {net_verdict}")

    # ── 1. AI Models ──────────────────────────────────────────────────────────
    print(f"\n  🤖 AI MODELS")
    print("  " + "─" * (W - 4))

    all_ok = True
    ai_ok  = False

    _primary = "gemini_flash" if config.GEMINI_ONLY_MODE else config.PRIMARY_LLM.lower()
    if _primary == "claude":
        _primary = "gemini_flash"
    _primary_label = {
        "gemini_flash": f"Gemini Flash [{config.GEMINI_FLASH_MODEL}]  PRIMARY ⚡",
        "gemini_pro":   f"Gemini Pro   [{config.GEMINI_PRO_MODEL}]   PRIMARY 🔬",
    }.get(_primary, f"Gemini Flash [{config.GEMINI_FLASH_MODEL}]  PRIMARY ⚡")
    print(f"  LLM routing: {_primary_label}")

    gemini_probe_ok = False
    if config.GOOGLE_API_KEY:
        try:
            t0 = time.perf_counter()
            gc = genai.Client(api_key=config.GOOGLE_API_KEY)
            resp = await gc.aio.models.generate_content(
                model=config.GEMINI_FLASH_MODEL,
                contents="Reply with exactly one word: OK",
                config=genai_types.GenerateContentConfig(
                    system_instruction="You are a terse assistant. Reply with one word only.",
                ),
            )
            rtt = (time.perf_counter() - t0) * 1000
            reply = (resp.text or "").strip()[:20]
            print(f"  Gemini Flash  [{config.GEMINI_FLASH_MODEL}]  ✅  {rtt:.0f} ms  '{reply}'")
            gemini_probe_ok = True
        except Exception as exc:
            print(f"  Gemini Flash  [{config.GEMINI_FLASH_MODEL}]  ❌  {_short_err(exc)}")
    else:
        print("  Gemini  — ⚠️  no GOOGLE_API_KEY set")

    or_probe_ok = False
    if getattr(config, "OPENROUTER_API_KEY", ""):
        t0_or = time.perf_counter()
        or_ok, or_err = await openrouter_preflight_ping()
        rtt_or = (time.perf_counter() - t0_or) * 1000
        if or_ok:
            print(f"  OpenRouter     [scout ping]        ✅  {rtt_or:.0f} ms")
            or_probe_ok = True
        else:
            print(f"  OpenRouter     [scout ping]        ❌  {or_err or 'request failed'}")
    else:
        print("  OpenRouter  — ⚠️  no OPENROUTER_API_KEY set")

    if gemini_probe_ok:
        set_gemini_stack_degraded(False)
        ai_ok = True
    elif or_probe_ok:
        set_gemini_stack_degraded(True)
        ai_ok = True
        print(
            "\n  ⚠️  Gemini unavailable — OpenRouter is PRIMARY for Eye + Brain until "
            "Gemini passes the hourly health check (or restart after quota reset)."
        )
    else:
        set_gemini_stack_degraded(False)

    # ── 2. Kalshi API ─────────────────────────────────────────────────────────
    print(f"\n  📈 KALSHI")
    print("  " + "─" * (W - 4))
    try:
        t0 = time.perf_counter()
        from kalshi_api import KalshiClient
        kc = KalshiClient()
        balance = await kc.get_balance()
        rtt = (time.perf_counter() - t0) * 1000
        if config.PAPER_TRADING:
            mode_text = "\033[96mSIMULATED (No Real Money)\033[0m"
        else:
            mode_text = "\033[92mREAL TRADING (Money at Risk!!)\033[0m"
            
        env_text = "LIVE (Real-time Prices)" if config.KALSHI_ENV.upper() == "PROD" else config.KALSHI_ENV.upper()
        auth_text = "LIVE" if config.KALSHI_ENV.upper() == "PROD" else config.KALSHI_ENV.upper()
        
        print(f"  Auth     [{auth_text}]  ✅  {rtt:.0f} ms")
        print(f"  Balance               ${balance/100:.2f}")
        print(f"  Market Data           {env_text}")
        print(f"  Execution             {mode_text}")

        # ── Portfolio Partitions ──
        c_chest = balance * config.CRYPTO_ALLOCATION_PCT
        t_chest = balance * config.TRADITIONAL_ALLOCATION_PCT
        print(f"\n  💰 PORTFOLIO PARTITIONS")
        print("  " + "─" * (W - 4))
        print(f"  💰 Crypto War Chest  : ${c_chest/100:>10.2f} (80%)")
        print(f"  💰 Event War Chest   : ${t_chest/100:>10.2f} (20%)")
    except Exception as exc:
        print(f"  Auth     [{config.KALSHI_ENV.upper()}]  ❌  {_short_err(exc)}")
        all_ok = False

    # ── 3. Alerts ─────────────────────────────────────────────────────────────
    print(f"\n  🔔 ALERTS")
    print("  " + "─" * (W - 4))
    print(f"  Discord  {'✅ Enabled' if config.DISCORD_WEBHOOK_URL else '⚠️  Not configured'}")
    # Email alert line removed per request

    # ── Verdict ───────────────────────────────────────────────────────────────
    if not (net_ok and ai_ok and all_ok):
        print("\n" + "═" * W)
        print("  📋 FAILURE MODES")
        print("  " + "─" * (W - 4))
        print("  Gemini ❌ & OpenRouter ❌ →  ❌ ABORT — no working AI API (set OPENROUTER_API_KEY and/or GOOGLE_API_KEY)")
        print("  Kalshi ❌        →  ❌ ABORT — can't place or monitor orders")
        print("  Network unstable →  ❌ ABORT — bad fills & missed orders")
        print("  " + "─" * (W - 4))

    if not net_ok:
        print("  ❌ ABORT: Network unstable. Check your connection.")
        print("═" * W + "\n")
        return False
    if not ai_ok:
        print("  ❌ ABORT: No working AI API. Set OPENROUTER_API_KEY (Trinity) or GOOGLE_API_KEY (Gemini).")
        print("═" * W + "\n")
        return False
    if not all_ok:
        print("  ❌ ABORT: Kalshi API unreachable. Check credentials.")
        print("═" * W + "\n")
        return False

    print("  ✅ All systems go — starting bot...")
    print("═" * W + "\n")
    return True


async def main():
    morning_report.mark_process_start()

    # Mutual exclusive CLI flags for trading mode
    parser = argparse.ArgumentParser(description="Kalshi Quant Sniper")
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--trading-money', action='store_true', help="DANGER: Execute real trades with Kalshi balance")
    group.add_argument('--trading-paper', action='store_true', help="SAFE: Simulated trades only (Default)")
    parser.add_argument('--cycles', type=int, help="Number of cycles to run before exiting (default: infinite)")
    parser.add_argument('--verbose', '-v', action='store_true', help="Show TRACE and DEBUG logs (dashboard mode: off)")
    parser.add_argument('-f', action='store_true', help=argparse.SUPPRESS)  # ignored; allows pm2 start ... -- bot.py -f
    parser.add_argument(
        '--test-morning-report',
        action='store_true',
        help="Send the morning operational Discord embed once at startup (format check)",
    )
    parser.add_argument(
        '--test-pnl-alerts',
        action='store_true',
        help=(
            "Smoke-test: fake trade fill + realized P&L close + Daily/Weekly/Monthly period embeds "
            "and CSV rows (Discord formatting)"
        ),
    )
    args = parser.parse_args()

    if args.trading_money:
        if getattr(config, "REQUIRE_LIVE_CONFIRM", True) and not getattr(
            config, "CONFIRM_LIVE_TRADING", False
        ):
            print(
                "\n❌ REFUSED: `--trading-money` requires CONFIRM_LIVE_TRADING=true in `.env` "
                "(acknowledges real-money risk).\n"
                "   Set CONFIRM_LIVE_TRADING=true on the server, or set REQUIRE_LIVE_CONFIRM=false "
                "only if you fully accept bypassing this guard.\n",
                file=sys.stderr,
            )
            sys.exit(2)

    # Override config logic based on CLI flags
    if args.trading_money:
        config.PAPER_TRADING = False
        config.CLAUDE_MODEL = config.LIVE_TRADE_MODEL   # Sonnet for real money
    else:
        # Default to PAPER if --trading-paper is passed OR no flag at all
        config.PAPER_TRADING = True
        config.CLAUDE_MODEL = config.PAPER_TRADE_MODEL  # Haiku for paper (~$1.50/day)

    # Suppress FutureWarning about Python 3.9 EOL (user will upgrade later)
    warnings.filterwarnings("ignore", category=FutureWarning)

    import fcntl
    import os
    lock_file_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'bot.lock')
    lock_file = open(lock_file_path, 'w')
    try:
        fcntl.lockf(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("\n❌ CRITICAL ERROR: The bot is already running in another terminal window!")
        print("Please close the other instance before starting a new one to prevent API rate limits blocking your account.")
        sys.exit(1)

    setup_logging(verbose=args.verbose)

    issues = config.validate_config()
    if issues:
        logger.error("Config invalid:")
        for issue in issues:
            logger.error("  • %s", issue)
        sys.exit(1)

    # ── Pre-flight check ──────────────────────────────────────────────────────
    if not await preflight_check():
        sys.exit(1)

    bot = KalshiBot()

    if args.test_morning_report:
        try:
            await morning_report.send_morning_report_safe(bot, force=True)
        except Exception as exc:
            logger.warning("--test-morning-report failed: %s", exc)

    if args.test_pnl_alerts:
        try:
            await pnl_tracker.run_pnl_test_alerts()
        except Exception as exc:
            logger.warning("--test-pnl-alerts failed: %s", exc)

    # Handle signals for graceful shutdown
    loop = asyncio.get_running_loop()
    def _shutdown():
        logger.info("Shutdown signal received — stopping after current cycle")
        bot._running = False

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _shutdown)

    try:
        await bot.run(max_cycles=args.cycles)
    finally:
        await bot.cleanup()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except (ConnectionError, OSError) as exc:
        logger.debug("Connection closed on exit: %s", exc)
        sys.exit(0)
