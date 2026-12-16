"""
reporting.py — Data aggregation for Daily P&L Dashboard and other reports.
Fetches balance/positions from Kalshi, queries TradeDB, and aggregates failover counts from agents.
Includes Equity Milestone Tracker (persistent highest round-hundred, Discord alert on new peak).
"""

import json
import logging
import os
from typing import Optional, Any

from database import TradeDB
from kalshi_api import KalshiClient

logger = logging.getLogger(__name__)

# Equity Milestone Tracker: persistent state file (same dir as bot)
_MILESTONES_FILENAME = "milestones.json"


def _milestones_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), _MILESTONES_FILENAME)


def get_highest_milestone_reached() -> int:
    """Return the highest $100 milestone reached (e.g. 300 for $300). Default 0."""
    path = _milestones_path()
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return int(data.get("highest_milestone_reached", 0))
    except Exception as exc:
        logger.debug("milestones read failed: %s", exc)
    return 0


def check_and_update_equity_milestone(total_equity_cents: int) -> tuple[bool, Optional[int]]:
    """
    If Total Equity crosses the next $100 milestone (e.g. $305 when highest was $200 → $300),
    update persistent state and return (True, new_milestone_dollars).
    Otherwise return (False, None).
    """
    if total_equity_cents is None or total_equity_cents < 0:
        return (False, None)
    total_equity_dollars = total_equity_cents / 100.0
    highest = get_highest_milestone_reached()
    next_milestone = highest + 100
    if total_equity_dollars < next_milestone:
        return (False, None)
    # Crossed the next round hundred: persist and return
    path = _milestones_path()
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"highest_milestone_reached": next_milestone}, f, indent=2)
    except Exception as exc:
        logger.warning("milestones write failed: %s", exc)
        return (False, None)
    return (True, next_milestone)


async def get_daily_pnl_dashboard_data(
    client: KalshiClient,
    db: TradeDB,
) -> dict[str, Any]:
    """
    Aggregate all data needed for the Daily P&L Dashboard.

    - Available cash & locked capital from Kalshi (get_balance, get_positions).
    - Total equity = available + locked.
    - Daily change, win rate, volume, top performer from DB (last 24h settled).
    - Eye/Brain failover counts and Alpha Saved from agents + DB.
    """
    try:
        balance_cents = await client.get_balance()
        positions = await client.get_positions()
    except Exception as exc:
        logger.warning("Dashboard: get_balance/get_positions failed: %s", exc)
        balance_cents = 0
        positions = []

    active_positions = [p for p in positions if getattr(p, "position", 0) != 0]
    locked_cents = sum(
        getattr(p, "market_exposure_cents", 0) or 0 for p in active_positions
    )
    available_cents = balance_cents
    total_equity_cents = available_cents + locked_cents

    sql_data = db.get_daily_pnl_dashboard_sql(last_hours=24.0)
    daily_change_cents = sql_data["daily_change_cents"]
    total_trades = sql_data["total_trades"]
    wins = sql_data["wins"]
    losses = sql_data["losses"]
    win_rate_pct = sql_data["win_rate_pct"]
    total_volume_cents = sql_data["total_volume_cents"]
    top_performer_ticker = sql_data["top_performer_ticker"]
    top_performer_avg_pnl_cents = sql_data.get("top_performer_avg_pnl_cents")

    try:
        from agents import get_failover_counts
        eye_failover_count, brain_failover_count = get_failover_counts()
    except Exception:
        eye_failover_count = brain_failover_count = 0

    alpha_saved_cents = db.get_alpha_saved_cents()

    # Ticker prefix for display (keep short)
    top_ticker_display = top_performer_ticker or "—"
    if top_ticker_display != "—" and len(top_ticker_display) > 12:
        top_ticker_display = top_ticker_display[:10] + "…"
    # Avg edge: rough % (avg PnL per 50¢ contract)
    avg_edge_display = "—"
    if top_performer_avg_pnl_cents is not None:
        avg_edge_pct = round(top_performer_avg_pnl_cents / 50.0, 1)
        avg_edge_display = f"+{avg_edge_pct}%"

    return {
        "available_cents": available_cents,
        "locked_cents": locked_cents,
        "total_equity_cents": total_equity_cents,
        "daily_change_cents": daily_change_cents,
        "total_trades": total_trades,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": win_rate_pct,
        "total_volume_cents": total_volume_cents,
        "top_performer_ticker": top_ticker_display,
        "top_performer_avg_pnl_display": avg_edge_display,
        "eye_failover_count": eye_failover_count,
        "brain_failover_count": brain_failover_count,
        "alpha_saved_cents": alpha_saved_cents,
    }
