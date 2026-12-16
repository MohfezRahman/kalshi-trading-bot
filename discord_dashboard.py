"""
discord_dashboard.py — Daily P&L Dashboard for Discord.
Builds the formatted message and sends it via the configured webhook.
Can be run standalone (python discord_dashboard.py) or triggered by bot.send_daily_recap().
"""

import asyncio
import logging
import os
import sys
from typing import Optional

import aiohttp
from dotenv import load_dotenv

load_dotenv()

# Add project root for imports
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config
from database import TradeDB
from kalshi_api import KalshiClient
from reporting import get_daily_pnl_dashboard_data

logger = logging.getLogger(__name__)


def format_daily_pnl_dashboard(data: dict) -> str:
    """
    Format the Daily P&L Dashboard message exactly as specified.
    data: dict from get_daily_pnl_dashboard_data().
    """
    total_equity = data["total_equity_cents"] / 100.0
    daily_change = data["daily_change_cents"] / 100.0
    available_cash = data["available_cents"] / 100.0
    locked_cash = data["locked_cents"] / 100.0
    win_rate = data["win_rate_pct"]
    wins = data["wins"]
    losses = data["losses"]
    total_volume = data["total_volume_cents"] / 100.0
    trade_count = data["total_trades"]
    top_ticker = data["top_performer_ticker"]
    avg_edge = data["top_performer_avg_pnl_display"]
    eye_failover_count = data["eye_failover_count"]
    brain_failover_count = data["brain_failover_count"]
    alpha_saved = data["alpha_saved_cents"] / 100.0

    # Status: healthy vs failover
    failover_status = "Healthy"
    if eye_failover_count or brain_failover_count:
        parts = []
        if eye_failover_count:
            parts.append(f"Eye backup chain: {eye_failover_count}")
        if brain_failover_count:
            parts.append(f"OpenRouter: {brain_failover_count}")
        failover_status = " | ".join(parts)
    status_emoji = "✅" if failover_status == "Healthy" else "🔄"

    daily_change_emoji = "📈" if daily_change >= 0 else "📉"
    daily_change_str = f"{daily_change:+.2f}" if daily_change != 0 else "0.00"

    lines = [
        "🚀 **Kalshi Bot: Daily P&L Dashboard** 🚀",
        f"Status: {status_emoji} Uptime ({failover_status})",
        "",
        "**[💰 THE MONEY]**",
        f"Total Equity: ${total_equity:.2f} ({daily_change_emoji} ${daily_change_str} Today)",
        f"Available Cash: ${available_cash:.2f}",
        f"Locked in Trades: ${locked_cash:.2f}",
        "",
        "**[📊 PERFORMANCE]**",
        f"Win Rate: {win_rate}% ({wins}W / {losses}L)",
        f"Volume: ${total_volume:.2f} traded across {trade_count} markets.",
        f"Top Performer: {top_ticker} ({avg_edge} Avg Edge)",
        "",
        "**[🛡️ RESILIENCE]**",
        f"Eye backup chain activations: {eye_failover_count}",
        f"Brain Failovers (OpenRouter): {brain_failover_count}",
        f"Alpha Saved: ~${alpha_saved:.2f}",
    ]
    return "\n".join(lines)


async def send_daily_recap_to_discord(
    webhook_url: str,
    content: Optional[str] = None,
    data: Optional[dict] = None,
) -> bool:
    """
    Send the Daily P&L Dashboard to Discord.
    If data is provided, format it and send. Else send content as-is.
    Returns True on success.
    """
    if data is not None:
        content = format_daily_pnl_dashboard(data)
    if not content:
        logger.warning("send_daily_recap_to_discord: no content to send")
        return False
    try:
        async with aiohttp.ClientSession() as session:
            payload = {"content": content}
            async with session.post(webhook_url, json=payload, timeout=10) as resp:
                if resp.status in (200, 204):
                    return True
                logger.warning("Discord dashboard send failed: HTTP %d", resp.status)
                return False
    except Exception as exc:
        logger.warning("Discord dashboard send error: %s", exc)
        return False


async def run_dashboard_once() -> bool:
    """
    Fetch dashboard data (using Kalshi client + DB), format, and send to Discord.
    Uses config for DB path and Discord webhook. Creates ephemeral client for balance/positions.
    """
    webhook_url = getattr(config, "DISCORD_WEBHOOK_URL", "") or os.getenv("DISCORD_WEBHOOK_URL", "")
    if not webhook_url:
        logger.warning("DISCORD_WEBHOOK_URL not set — skipping dashboard send")
        return False

    db_path = getattr(config, "DB_PATH", "trades.db")
    db = TradeDB(db_path)
    client = KalshiClient(
        api_key_id=config.KALSHI_API_KEY_ID,
        private_key_path=config.KALSHI_PRIVATE_KEY_PATH,
        base_url=config.KALSHI_BASE_URL,
    )
    try:
        data = await get_daily_pnl_dashboard_data(client, db)
        return await send_daily_recap_to_discord(webhook_url, data=data)
    finally:
        await client.close()


def main() -> int:
    """CLI entrypoint: run dashboard once and exit."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    ok = asyncio.run(run_dashboard_once())
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
