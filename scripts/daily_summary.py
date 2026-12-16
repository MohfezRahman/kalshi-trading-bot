"""
daily_summary.py — Overnight performance summary (sent at 9 AM ET).

Aggregates:
  - Overnight PnL (last 24h) + trade counts from DB
  - Brain resilience heuristics from signals + reasoning blobs
  - Sniper Efficiency (Sniper Guard cancellations vs orders placed)
  - System Health (PM2 + RAM + Observation Only from bot_status.json)
  - Last 3 signal rows

Then sends a single Discord embed using AlertManager.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import sys

# Ensure project root (contains config.py, alerts.py, database.py) is on sys.path.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from alerts import AlertManager
from database import TradeDB


def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _pm2_status(process_name: str, timeout_secs: float = 1.2) -> str:
    try:
        cp = subprocess.run(
            ["pm2", "jlist"],
            capture_output=True,
            text=True,
            timeout=timeout_secs,
        )
        if cp.returncode != 0:
            return "pm2_error"
        data = json.loads(cp.stdout or "[]")
        for p in data:
            name = p.get("name") or (p.get("pm2_env") or {}).get("name")
            if name == process_name:
                return str((p.get("pm2_env") or {}).get("status") or p.get("status") or "running")
        return "not_found"
    except Exception:
        return "unknown"


def _memory_snapshot(threshold_gb: float = 1.5) -> tuple[Optional[float], float, bool]:
    try:
        import psutil

        vm = psutil.virtual_memory()
        avail_gb = vm.available / (1024**3)
        return avail_gb, threshold_gb, avail_gb >= threshold_gb
    except Exception:
        return None, threshold_gb, False


def _read_bot_status(status_path: Path) -> dict[str, Any]:
    try:
        if not status_path.exists():
            return {}
        payload = json.loads(status_path.read_text(encoding="utf-8"))
        remaining_mins = payload.get("observation_only_remaining_minutes")
        obs_active = bool(payload.get("observation_only_active"))
        if obs_active:
            return {
                "observation_only_line": f"Observation Only: ACTIVE ({remaining_mins:.1f} min remaining)"
                if remaining_mins is not None
                else "Observation Only: ACTIVE",
            }
        return {"observation_only_line": "Observation Only: not active"}
    except Exception:
        return {"observation_only_line": "Observation Only: unknown"}


def _load_reasoning(row_value: Optional[str]) -> dict[str, Any]:
    if not row_value:
        return {}
    try:
        data = json.loads(row_value)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _has_any_text(reasoning: dict[str, Any], needles: list[str]) -> bool:
    if not reasoning:
        return False
    blob_parts: list[str] = []
    for v in reasoning.values():
        if isinstance(v, str):
            blob_parts.append(v)
    blob = " ".join(blob_parts).lower()
    return any(n.lower() in blob for n in needles)


def _cloud_savings_heuristic(db_path: str, last_hours: float = 24.0) -> dict[str, Any]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(
            """
            SELECT id, action, consensus_score, forecasting, sentiment, secondary, reasoning, created_at
            FROM signals
            WHERE created_at >= datetime('now', ?)
            """,
            (f"-{last_hours} hours",),
        )
        total_attempts = 0
        primary_brain_successes = 0
        gemini_failover_triggers = 0
        neutral_timeout_skips = 0

        for row in cur.fetchall():
            total_attempts += 1
            reasoning = _load_reasoning(row["reasoning"])

            f = row["forecasting"]
            s = row["sentiment"]
            sec = row["secondary"]

            is_neutral_timeout = _has_any_text(
                reasoning, ["neutral: timeout", "timed out", "timeout"]
            )
            is_neutral_score = (
                (f is not None and float(f) == 0.5)
                or (s is not None and float(s) == 0.5)
                or (sec is not None and float(sec) == 0.5)
            )
            if is_neutral_timeout and is_neutral_score:
                neutral_timeout_skips += 1

            is_gemini_failover = _has_any_text(reasoning, ["gemini failover", "fallback", "openrouter_failover"])
            if is_gemini_failover:
                gemini_failover_triggers += 1

            any_not_neutral = (
                (f is not None and float(f) != 0.5)
                or (s is not None and float(s) != 0.5)
                or (sec is not None and float(sec) != 0.5)
            )
            if (not is_neutral_timeout) and any_not_neutral:
                primary_brain_successes += 1

        # Local Ollama savings removed — field kept at 0 for dashboard compatibility.
        cloud_savings_usd = 0.0
        return {
            "total_attempts": total_attempts,
            "primary_brain_successes": primary_brain_successes,
            "gemini_failover_triggers": gemini_failover_triggers,
            "neutral_timeout_skips": neutral_timeout_skips,
            "cloud_savings_usd": cloud_savings_usd,
        }
    finally:
        conn.close()


def _sniper_guard_canceled_from_log(log_path: str, last_hours: float = 24.0) -> int:
    """
    Count log lines:
      [SNIPER GUARD] Canceled trade: ...
    within the last N hours.
    """
    if not log_path or not os.path.exists(log_path):
        return 0

    cutoff_epoch = time.time() - last_hours * 3600.0
    pat = re.compile(r"^\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+\[.*?\]\s+bot\s+—\s+\[SNIPER GUARD\]\s+Canceled trade:")
    canceled = 0

    try:
        size = os.path.getsize(log_path)
        # Read last 10MB for speed; still filters by cutoff timestamp.
        start = max(0, size - 10_000_000)
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            f.seek(start)
            for line in f:
                if "[SNIPER GUARD] Canceled trade" not in line:
                    continue
                m = pat.match(line)
                if not m:
                    # Fallback: attempt parse the first token anyway.
                    ts_prefix = line[:23]
                    try:
                        dt = datetime.strptime(ts_prefix, "%Y-%m-%d %H:%M:%S,%f")
                        epoch = time.mktime(dt.timetuple())
                        if epoch >= cutoff_epoch:
                            canceled += 1
                    except Exception:
                        continue
                else:
                    ts = m.group(1)
                    try:
                        dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S,%f")
                        epoch = time.mktime(dt.timetuple())
                        if epoch >= cutoff_epoch:
                            canceled += 1
                    except Exception:
                        continue
    except Exception:
        return 0

    return canceled


def _sniper_guard_executed_signals(db_path: str, last_hours: float = 24.0) -> int:
    """
    Count signals that were buy_* and had at least one order created in window.
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """
            SELECT COUNT(DISTINCT o.signal_id) AS n
            FROM orders o
            JOIN signals s ON o.signal_id = s.id
            WHERE o.created_at >= datetime('now', ?)
              AND o.order_status IN ('executed', 'paper')
              AND s.action IN ('buy_yes','buy_no')
            """,
            (f"-{last_hours} hours",),
        ).fetchone()
        return int(row["n"] if row else 0)
    finally:
        conn.close()


def _panic_events_from_log(log_path: str, last_hours: float = 24.0) -> int:
    """
    Count "[PANIC]" lines that include flatline/liquidation in the last N hours.
    """
    if not log_path or not os.path.exists(log_path):
        return 0

    cutoff_epoch = time.time() - last_hours * 3600.0
    panic_events = 0

    # Example logger line:
    # 2026-03-18 14:28:26,085 [ERROR] bot — [PANIC] Automatic Flatline triggered due to X. Portfolio secured.
    pat = re.compile(
        r"^\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}).*\[PANIC\].*(Flatline|flatline|liquidation|Liquidation)",
    )

    try:
        size = os.path.getsize(log_path)
        start = max(0, size - 10_000_000)  # last 10MB
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            f.seek(start)
            for line in f:
                if "[PANIC]" not in line:
                    continue
                m = pat.match(line)
                if not m:
                    continue
                ts = m.group(1)
                try:
                    dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S,%f")
                    epoch = time.mktime(dt.timetuple())
                    if epoch >= cutoff_epoch:
                        panic_events += 1
                except Exception:
                    continue
    except Exception:
        return 0

    return panic_events


def _last_signals(db_path: str, limit: int = 3) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT id, created_at, ticker, action, consensus_score
            FROM signals
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _pnl_last_24h(db: TradeDB, last_hours: float = 24.0) -> dict[str, Any]:
    data = db.get_market_close_report_data(last_hours=last_hours)
    total_pnl_cents = int(data.get("total_pnl_cents") or 0)
    total_trades = int(data.get("total_trades") or 0)

    # win rate from realized outcomes in the same window
    conn = sqlite3.connect(db.db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """
            SELECT
              COUNT(*) AS n,
              SUM(correct) AS wins
            FROM outcomes
            WHERE created_at >= datetime('now', ?)
            """,
            (f"-{last_hours} hours",),
        ).fetchone()
        n = int(row["n"] if row else 0)
        wins = int(row["wins"] if row and row["wins"] is not None else 0)
        win_rate_pct = (wins / n * 100.0) if n else None
    finally:
        conn.close()

    pnl_str = f"${total_pnl_cents / 100.0:+.2f}" if total_pnl_cents != 0 else "$0.00"
    return {
        "pnl_cents": total_pnl_cents,
        "pnl_str": pnl_str,
        "trades": total_trades,
        "win_rate_pct": win_rate_pct,
        "avg_slippage_cents": data.get("avg_slippage_cents"),
        "avg_exec_delta_ms": data.get("avg_exec_delta_ms"),
        "best_trade_ticker": data.get("best_trade_ticker"),
        "worst_slippage_ticker": data.get("worst_slippage_ticker"),
    }


async def main_async() -> None:
    root = _project_root()
    db = TradeDB()
    db_path = db.db_path

    pm2_status = _pm2_status("kalshibot-live")
    avail_gb, threshold_gb, ok = _memory_snapshot(1.5)
    if avail_gb is None:
        ram_line = "RAM: available — (psutil error)"
    else:
        ram_line = f"RAM: available={avail_gb:.2f}GB (threshold {threshold_gb:.2f}GB)"

    bot_status_path = root / "data" / "bot_status.json"
    bot_status = _read_bot_status(bot_status_path)

    last_signals = _last_signals(db_path, limit=3)
    pnl = _pnl_last_24h(db, last_hours=24.0)

    cloud = _cloud_savings_heuristic(db_path, last_hours=24.0)

    bot_log_path = getattr(config, "LOG_FILE", str(root / "bot.log"))
    sniper_canceled = _sniper_guard_canceled_from_log(bot_log_path, last_hours=24.0)
    sniper_executed = _sniper_guard_executed_signals(db_path, last_hours=24.0)
    panic_events = _panic_events_from_log(bot_log_path, last_hours=24.0)
    sniper_eff = None
    denom = sniper_canceled + sniper_executed
    if denom > 0:
        sniper_eff = sniper_executed / denom

    summary = {
        **pnl,
        "cloud_savings_usd": cloud.get("cloud_savings_usd"),
        "primary_brain_successes": cloud.get("primary_brain_successes", 0),
        "gemini_failover_triggers": cloud.get("gemini_failover_triggers", 0),
        "neutral_timeout_skips": cloud.get("neutral_timeout_skips", 0),
        "sniper_canceled": sniper_canceled,
        "sniper_executed": sniper_executed,
        "sniper_efficiency": sniper_eff,
        "health": {
            "pm2_status": pm2_status,
            "ram_line": ram_line,
            "panic_events": panic_events,
            "observation_only_line": bot_status.get("observation_only_line", "Observation Only: unknown"),
        },
        "last_signals": last_signals,
    }

    # Send via AlertManager (single embed).
    alerts = AlertManager()
    await alerts.alert_daily_summary(summary=summary)
    await alerts.close()


def main() -> None:
    # Avoid noisy tracebacks in cron; still fail loudly via exit code.
    import asyncio

    asyncio.run(main_async())


if __name__ == "__main__":
    main()

