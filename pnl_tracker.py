"""
pnl_tracker.py — Daily / Weekly / Monthly equity P&L vs persisted anchors (Kalshi + Polymarket).

Persists ``data/pnl_state.json`` and appends completed periods to ``data/pnl_track_book.csv``.
Uses the same local timezone semantics as morning report (``PNL_REPORT_TIMEZONE`` / ``MORNING_REPORT_TIMEZONE``).
"""

from __future__ import annotations

import csv
import json
import logging
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import config

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent
PNL_TRACK_BOOK_PATH = _ROOT / "data" / "pnl_track_book.csv"
PNL_STATE_PATH = _ROOT / "data" / "pnl_state.json"

CSV_COLUMNS = (
    "Date",
    "Timeframe",
    "Starting Balance",
    "Ending Balance",
    "Net Profit ($)",
    "ROI (%)",
)


def _safe_tz() -> ZoneInfo:
    raw = (
        getattr(config, "PNL_REPORT_TIMEZONE", None)
        or getattr(config, "MORNING_REPORT_TIMEZONE", None)
        or "America/New_York"
    )
    raw = str(raw).strip() or "America/New_York"
    try:
        return ZoneInfo(raw)
    except Exception:
        logger.warning("Invalid PNL_REPORT_TIMEZONE=%r — using UTC", raw)
        return ZoneInfo("UTC")


def monday_of(d: date) -> date:
    """Monday-start week (ISO weekday: Monday=0)."""
    return d - timedelta(days=d.weekday())


def last_day_of_calendar_month(ym: str) -> date:
    """``ym`` is 'YYYY-MM'. Return last calendar day in that month."""
    y, m = map(int, ym.split("-"))
    if m == 12:
        return date(y, 12, 31)
    return date(y, m + 1, 1) - timedelta(days=1)


def compute_roi_pct(start_balance: float, end_balance: float) -> float:
    if start_balance > 1e-9:
        return 100.0 * (end_balance - start_balance) / start_balance
    return 0.0 if abs(end_balance - start_balance) < 1e-9 else 0.0


def seconds_until_next_local_midnight() -> float:
    """Wall-clock seconds until the next 00:00:00 in the P&L timezone."""
    tz = _safe_tz()
    now = datetime.now(tz)
    next_mid = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    delta = (next_mid - now).total_seconds()
    return max(1.0, delta)


def _default_state() -> dict[str, Any]:
    tz = _safe_tz()
    today = datetime.now(tz).date()
    wm = monday_of(today)
    ym = today.strftime("%Y-%m")
    return {
        "timezone": str(tz),
        "daily": {"period_start_date": today.isoformat(), "start_equity": 0.0},
        "weekly": {"period_start_monday": wm.isoformat(), "start_equity": 0.0},
        "monthly": {"period_start_ym": ym, "start_equity": 0.0},
    }


def load_state() -> dict[str, Any]:
    if not PNL_STATE_PATH.exists():
        return _default_state()
    try:
        with open(PNL_STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return _default_state()
        for key in ("daily", "weekly", "monthly"):
            if key not in data:
                return _default_state()
        return data
    except Exception as exc:
        logger.warning("pnl_state.json read failed (%s) — resetting defaults", exc)
        return _default_state()


def save_state(state: dict[str, Any]) -> None:
    PNL_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PNL_STATE_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, PNL_STATE_PATH)


def get_last_known_good_equity_usd(*, floor_usd: float = 0.0) -> float:
    """
    Return the best cached equity from pnl_state.json.

    Priority:
    1) explicit ``last_known_good_equity_usd`` (if present)
    2) max(daily/weekly/monthly start_equity)
    """
    try:
        state = load_state()
        explicit = float(state.get("last_known_good_equity_usd", 0.0) or 0.0)
        anchors = []
        for key in ("daily", "weekly", "monthly"):
            node = state.get(key, {}) or {}
            anchors.append(float(node.get("start_equity", 0.0) or 0.0))
        best = max([explicit] + anchors)
        return best if best >= float(floor_usd) else 0.0
    except Exception:
        return 0.0


def _persist_last_known_good_equity_usd(equity_usd: float) -> None:
    if equity_usd <= 0:
        return
    try:
        state = load_state()
        prev = float(state.get("last_known_good_equity_usd", 0.0) or 0.0)
        if equity_usd > prev:
            state["last_known_good_equity_usd"] = float(equity_usd)
            save_state(state)
    except Exception as exc:
        logger.debug("P&L: could not persist last_known_good_equity_usd: %s", exc)


async def fetch_total_equity_usd(kalshi_bot: Any) -> float:
    """Fetch equity per configured PNL_SOURCE_OF_TRUTH."""
    k_usd = 0.0
    kalshi_ok = False
    try:
        # Bind Kalshi REST session to the active loop before issuing calls.
        ensure = getattr(kalshi_bot.client, "_ensure_session", None)
        if callable(ensure):
            await ensure()
        bal = await kalshi_bot.client.get_balance()
        k_usd = float(bal) / 100.0
        kalshi_ok = k_usd > 0.0
    except Exception as exc:
        logger.warning("P&L: Kalshi balance failed: %s", exc)
    if not kalshi_ok:
        # Never collapse equity to $0.00 on transient API failures.
        cached = get_last_known_good_equity_usd(floor_usd=1.0)
        if cached > 0.0:
            logger.warning(
                "P&L: using cached last-known equity $%.2f because live Kalshi balance was unavailable/zero",
                cached,
            )
            k_usd = cached
    src = (getattr(config, "PNL_SOURCE_OF_TRUTH", "kalshi") or "kalshi").strip().lower()
    if src in ("kalshi+polymarket", "kalshi_polymarket", "kalshi+poly", "both"):
        p_usd = 0.0
        try:
            from polymarket_api import PolymarketAPI

            api = PolymarketAPI()
            p_usd = float(await api.fetch_collateral_balance_usd())
            if p_usd <= 0.0:
                fb = float(getattr(config, "POLY_COLLATERAL_FALLBACK_USD", 0.0) or 0.0)
                if fb > 0.0:
                    logger.warning(
                        "P&L: Polymarket collateral returned $0.00; forcing fallback $%.2f",
                        fb,
                    )
                    p_usd = fb
        except Exception as exc:
            logger.warning("P&L: Polymarket balance failed: %s", exc)
            # Operator-requested fallback to preserve combined-equity sizing/guardrails when Poly is flaky.
            try:
                p_usd = float(getattr(config, "POLY_COLLATERAL_FALLBACK_USD", 0.0) or 0.0)
                if p_usd > 0:
                    logger.warning(
                        "P&L: using POLY_COLLATERAL_FALLBACK_USD=$%.2f (Polymarket unreachable)",
                        p_usd,
                    )
            except Exception:
                p_usd = 0.0
        total = k_usd + p_usd
        _persist_last_known_good_equity_usd(total)
        return total
    _persist_last_known_good_equity_usd(k_usd)
    return k_usd


def sanitize_track_book_if_suspect(current_equity_usd: float) -> None:
    """
    If pnl_track_book.csv appears to contain smoke-test / incorrect anchor balances
    (e.g. $10,000 rows on a small live account), rotate it aside so live rows resume cleanly.
    """
    if not getattr(config, "PNL_SANITIZE_TRACK_BOOK", True):
        return
    try:
        if not PNL_TRACK_BOOK_PATH.exists():
            return
        with open(PNL_TRACK_BOOK_PATH, "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f.readlines() if ln.strip()]
        if len(lines) < 2:
            return
        last = lines[-1]
        if last.lower().startswith("date,timeframe"):
            return
        parts = [p.strip() for p in last.split(",")]
        if len(parts) < 6:
            return
        start_b = float(parts[2])
        end_b = float(parts[3])
        mx = max(start_b, end_b)
        ce = float(current_equity_usd or 0.0)
        # Heuristic: if CSV implies a multi-thousand account but current equity is tiny, it's probably test rows.
        if ce > 0 and mx >= 5000.0 and mx >= max(5000.0, ce * 10.0) and ce <= 1000.0:
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            rotated = PNL_TRACK_BOOK_PATH.with_name(f"pnl_track_book.suspect.{ts}.bak.csv")
            os.replace(PNL_TRACK_BOOK_PATH, rotated)
            logger.warning(
                "P&L: rotated suspect track book (%s) → %s (current equity $%.2f; last row start/end $%.2f/$%.2f)",
                PNL_TRACK_BOOK_PATH,
                rotated,
                ce,
                start_b,
                end_b,
            )
    except Exception as exc:
        # This should be very rare; warn so operators notice sanitize failures.
        logger.warning("P&L: track book sanitize failed (%s)", exc)


def append_track_book_row(
    *,
    row_date: str,
    timeframe: str,
    starting_balance: float,
    ending_balance: float,
    net_profit: float,
    roi_pct: float,
) -> None:
    """Append one CSV row; write header if the file is new."""
    PNL_TRACK_BOOK_PATH.parent.mkdir(parents=True, exist_ok=True)
    new_file = not PNL_TRACK_BOOK_PATH.exists()
    with open(PNL_TRACK_BOOK_PATH, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(CSV_COLUMNS)
        w.writerow(
            [
                row_date,
                timeframe,
                f"{starting_balance:.2f}",
                f"{ending_balance:.2f}",
                f"{net_profit:.2f}",
                f"{roi_pct:.4f}",
            ]
        )


async def check_and_close_pnl_periods(kalshi_bot: Any) -> None:
    """
    If calendar day / week / month has rolled vs persisted anchors, record P&L,
    notify Discord, and advance anchors. Safe to call on startup and on schedule.
    """
    if not getattr(config, "PNL_REPORT_ENABLED", True):
        return
    if not PNL_STATE_PATH.exists():
        await initialize_pnl_state_if_needed(kalshi_bot)
        return

    tz = _safe_tz()
    today = datetime.now(tz).date()
    end_e = await fetch_total_equity_usd(kalshi_bot)
    sanitize_track_book_if_suspect(end_e)

    state = load_state()
    state["timezone"] = str(tz)

    cy = today.strftime("%Y-%m")
    wm = monday_of(today)

    d0 = date.fromisoformat(state["daily"]["period_start_date"])
    pwm = date.fromisoformat(state["weekly"]["period_start_monday"])
    pm = state["monthly"]["period_start_ym"]

    from notifier import notify_pnl_report_discord

    # Monthly first → weekly → daily (same end_e for all closes in this invocation)
    if cy > pm:
        start_m = float(state["monthly"]["start_equity"])
        net_m = end_e - start_m
        roi_m = compute_roi_pct(start_m, end_e)
        rd = last_day_of_calendar_month(pm)
        append_track_book_row(
            row_date=rd.isoformat(),
            timeframe="Monthly",
            starting_balance=start_m,
            ending_balance=end_e,
            net_profit=net_m,
            roi_pct=roi_m,
        )
        await notify_pnl_report_discord(
            timeframe="Monthly",
            start_balance=start_m,
            end_balance=end_e,
            net_profit=net_m,
            roi_pct=roi_m,
        )
        state["monthly"] = {"period_start_ym": cy, "start_equity": end_e}
        logger.info(
            "P&L Monthly recorded — %s ending equity $%.2f (net %+.2f, ROI %.4f%%)",
            rd.isoformat(),
            end_e,
            net_m,
            roi_m,
        )

    if wm > pwm:
        start_w = float(state["weekly"]["start_equity"])
        net_w = end_e - start_w
        roi_w = compute_roi_pct(start_w, end_e)
        report_d = pwm + timedelta(days=6)
        append_track_book_row(
            row_date=report_d.isoformat(),
            timeframe="Weekly",
            starting_balance=start_w,
            ending_balance=end_e,
            net_profit=net_w,
            roi_pct=roi_w,
        )
        await notify_pnl_report_discord(
            timeframe="Weekly",
            start_balance=start_w,
            end_balance=end_e,
            net_profit=net_w,
            roi_pct=roi_w,
        )
        state["weekly"] = {"period_start_monday": wm.isoformat(), "start_equity": end_e}
        gap_w = (wm - pwm).days // 7
        if gap_w > 1:
            logger.warning(
                "P&L Weekly: skipped %s week(s) without close — single row for week starting %s",
                gap_w - 1,
                pwm.isoformat(),
            )
        logger.info(
            "P&L Weekly recorded — week starting %s (net %+.2f, ROI %.4f%%)",
            pwm.isoformat(),
            net_w,
            roi_w,
        )

    if today > d0:
        start_d = float(state["daily"]["start_equity"])
        net_d = end_e - start_d
        roi_d = compute_roi_pct(start_d, end_e)
        gap_days = (today - d0).days
        if gap_days > 1:
            logger.warning(
                "P&L Daily: %s calendar day(s) without close — recording one row for %s",
                gap_days,
                d0.isoformat(),
            )
        append_track_book_row(
            row_date=d0.isoformat(),
            timeframe="Daily",
            starting_balance=start_d,
            ending_balance=end_e,
            net_profit=net_d,
            roi_pct=roi_d,
        )
        await notify_pnl_report_discord(
            timeframe="Daily",
            start_balance=start_d,
            end_balance=end_e,
            net_profit=net_d,
            roi_pct=roi_d,
        )
        state["daily"] = {"period_start_date": today.isoformat(), "start_equity": end_e}
        logger.info(
            "P&L Daily recorded — %s (net %+.2f, ROI %.4f%%)",
            d0.isoformat(),
            net_d,
            roi_d,
        )

    save_state(state)


async def initialize_pnl_state_if_needed(kalshi_bot: Any) -> None:
    """On first run, set starting anchors to current equity (no historical backfill)."""
    if not getattr(config, "PNL_REPORT_ENABLED", True):
        return
    if PNL_STATE_PATH.exists():
        return
    tz = _safe_tz()
    today = datetime.now(tz).date()
    wm = monday_of(today)
    ym = today.strftime("%Y-%m")
    eq = await fetch_total_equity_usd(kalshi_bot)
    sanitize_track_book_if_suspect(eq)
    state = {
        "timezone": str(tz),
        "daily": {"period_start_date": today.isoformat(), "start_equity": eq},
        "weekly": {"period_start_monday": wm.isoformat(), "start_equity": eq},
        "monthly": {"period_start_ym": ym, "start_equity": eq},
    }
    save_state(state)
    logger.info(
        "P&L state initialized — anchors set (daily %s, weekly Mon %s, monthly %s) equity=$%.2f",
        today.isoformat(),
        wm.isoformat(),
        ym,
        eq,
    )


async def run_pnl_test_alerts() -> None:
    """
    Smoke-test Discord + CSV: fake trade fill, fake realized close, fake Daily/Weekly/Monthly P&L rows.
    """
    from notifier import (
        notify_pnl_report_discord,
        notify_trade_closed_discord,
        notify_trade_fill_discord,
    )

    tz = _safe_tz()
    today = datetime.now(tz).strftime("%Y-%m-%d")
    start = 10000.0
    end = 10150.50
    net = end - start
    roi = compute_roi_pct(start, end)

    await notify_trade_fill_discord(
        venue="Kalshi",
        action="buy",
        side="yes",
        ticker="KXTEST-PNL-SMOKE",
        size=10,
        price_cents=48,
        total_value_usd=4.80,
        is_paper=True,
        consensus_score=0.71,
        edge=0.12,
        category="Crypto",
    )
    await notify_trade_closed_discord(
        ticker="KXTEST-PNL-SMOKE",
        side="yes",
        contracts=10,
        net_profit_usd=12.50,
        roi_pct=25.0,
        cost_basis_usd=50.0,
        is_paper=True,
    )

    for tf in ("Daily", "Weekly", "Monthly"):
        await notify_pnl_report_discord(
            timeframe=tf,
            start_balance=start,
            end_balance=end,
            net_profit=net,
            roi_pct=roi,
        )
        if getattr(config, "PNL_TEST_WRITE_CSV", False):
            append_track_book_row(
                row_date=today,
                timeframe=tf,
                starting_balance=start,
                ending_balance=end,
                net_profit=net,
                roi_pct=roi,
            )
    logger.info(
        "P&L test: trade fill + trade closed + 3 period rows → %s",
        PNL_TRACK_BOOK_PATH,
    )
