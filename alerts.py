"""
alerts.py — Discord-only alerting
Sends notifications for trades, losses, balance warnings, and critical events.
Email support has been removed — Discord webhook is the single channel.

v3 additions
------------
  send_startup()       — "Bot Started" embed on every process launch (version from config)
  send_tier_degraded() — fires when the price feed stays on Tier 2/3 > 10 min,
                         indicating Binance WS is dead (not just flapping)
"""

import asyncio
import logging
from datetime import datetime
from typing import Optional
from dataclasses import dataclass

import re
import aiohttp

import config
from notifier import notify_trade_fill_discord
from security_masker import mask_obj, mask_secrets

logger = logging.getLogger(__name__)

# Patterns that may indicate credentials; redact before sending to Discord
_CREDENTIAL_PATTERN = re.compile(
    r"(sk-[a-zA-Z0-9\-_]{20,}|"
    r"api[_-]?key[\s=:]+['\"]?[a-zA-Z0-9\-_]{20,}|"
    r"token[\s=:]+['\"]?[a-zA-Z0-9\-_.]{20,}|"
    r"Bearer\s+[a-zA-Z0-9\-_.]+)",
    re.IGNORECASE,
)


def _redact_secrets(text: str, max_len: int = 500) -> str:
    """Redact credential-like substrings from text sent to Discord. Returns truncated, safe string."""
    if not text or not isinstance(text, str):
        return ""
    # Exact secret masking (config values).
    out = mask_secrets(text)
    # Additional heuristic masking (token-like patterns).
    out = _CREDENTIAL_PATTERN.sub("[REDACTED]", out)
    return out[:max_len] + ("..." if len(out) > max_len else "")


@dataclass
class TradeAlert:
    """Schema for a trade alert."""
    ticker: str
    side: str           # "yes" | "no"
    count: int
    price_cents: int
    consensus_score: float
    cost_cents: int
    edge: float
    is_paper: bool = False
    category: str = ""
    action: str = "buy"  # "buy" | "sell" (Kalshi)
    fill_price_cents: Optional[int] = None  # actual fill; defaults to price_cents in notifier


@dataclass
class LossAlert:
    """Schema for loss/warning alert."""
    alert_type: str     # "consecutive_losses" | "daily_loss" | "balance_low"
    message: str
    severity: str       # "warning" | "critical"


@dataclass
class ArbitrageAlert:
    """Schema for a risk-free arbitrage execution alert."""
    ticker: str
    yes_cost: int       # YES leg ask price in cents
    no_cost: int        # NO leg ask price in cents
    quantity: int       # number of contract sets bought
    is_paper: bool = False


class DiscordAlerter:
    """Send alerts to Discord via webhook."""

    def __init__(self, webhook_url: str):
        self.webhook_url = webhook_url
        self.session: Optional[aiohttp.ClientSession] = None

    async def _ensure_session(self):
        if self.session is None:
            self.session = aiohttp.ClientSession(trust_env=False)

    async def send_startup(
        self,
        version: str,
        mode: str,
        model: str,
        kalshi_env: str,
        paper_trading: bool,
        symbols: Optional[list] = None,
    ):
        """
        Post a 'Bot Started' embed immediately after launch.
        Lets you confirm exactly which version, model, and environment is live.
        """
        await self._ensure_session()

        color  = 0x2ECC71 if not paper_trading else 0x3498DB   # green = live, blue = paper
        mode_emoji = "💰" if not paper_trading else "🧪"
        env_label  = kalshi_env.upper()

        fields = [
            {"name": "Version",      "value": f"`v{version}`",    "inline": True},
            {"name": "Mode",         "value": f"{mode_emoji} {mode}", "inline": True},
            {"name": "Model",        "value": f"`{model}`",       "inline": True},
            {"name": "Kalshi Env",   "value": env_label,          "inline": True},
        ]
        if symbols:
            fields.append({"name": "Price Feed", "value": ", ".join(symbols), "inline": True})

        ping = f"<@{config.DISCORD_USER_ID}>" if config.DISCORD_USER_ID else ""
        embed = {
            "title": "🚀 KalshiBot Started",
            "description": f"Bot is **online** and entering the main loop.",
            "color": color,
            "fields": fields,
            "footer": {"text": f"KalshiBot v{version} — startup notification"},
            "timestamp": datetime.utcnow().isoformat() + "Z",
        }
        payload: dict = {"embeds": [embed]}
        if ping:
            payload["content"] = ping
        payload = mask_obj(payload)

        try:
            async with self.session.post(self.webhook_url, json=payload, timeout=5) as resp:
                if resp.status not in (200, 204):
                    logger.warning("Discord startup alert failed: HTTP %d", resp.status)
        except Exception as exc:
            logger.warning("Discord startup alert error: %s", exc)

    async def send_tier_degraded(
        self,
        active_tier: int,
        source_name: str,
        minutes_on_tier: float,
    ):
        """
        Fire when the price feed has been stuck on Tier 2 or 3 for > 10 minutes.
        This indicates Tier 1 (Binance WS) is dead — not a transient flap.
        """
        await self._ensure_session()

        ping = f"<@{config.DISCORD_USER_ID}>" if config.DISCORD_USER_ID else "@everyone"
        embed = {
            "title": f"⚠️ Price Feed Degraded — Tier {active_tier} ({source_name})",
            "description": (
                f"The price feed has been on **Tier {active_tier}** (`{source_name}`) "
                f"for **{minutes_on_tier:.0f} minutes**.\n\n"
                f"Tier 1 (Binance WebSocket) appears permanently down — possible causes:\n"
                f"• **Geo-block / HTTP 451** — Binance is unavailable in your region\n"
                f"• **Network outage** — VPN/ISP blocking `stream.binance.com`\n"
                f"• **API rate limit** — unexpected from a public stream; check logs\n\n"
                f"Crypto price context will use `{source_name}` until recovery."
            ),
            "color": 0xFFAA00,   # amber — degraded but not down
            "fields": [
                {"name": "Active Tier",    "value": f"Tier {active_tier}",        "inline": True},
                {"name": "Source",         "value": source_name,                   "inline": True},
                {"name": "Time on Tier",   "value": f"{minutes_on_tier:.0f} min",  "inline": True},
            ],
            "footer": {"text": "Binance WS auto-recovery probe runs every 30 s"},
            "timestamp": datetime.utcnow().isoformat() + "Z",
        }
        payload = {"content": ping, "embeds": [embed]}
        payload = mask_obj(payload)
        try:
            async with self.session.post(self.webhook_url, json=payload, timeout=5) as resp:
                if resp.status not in (200, 204):
                    logger.warning("Discord tier_degraded alert failed: HTTP %d", resp.status)
        except Exception as exc:
            logger.warning("Discord tier_degraded alert error: %s", exc)

    async def close(self):
        if self.session:
            await self.session.close()

    def _post_masked(self, payload: dict, timeout: int = 5):
        """POST masked payload to Discord (prevents secret leakage)."""
        masked = mask_obj(payload)
        return self.session.post(self.webhook_url, json=masked, timeout=timeout)

    async def send_trade(self, alert: TradeAlert):
        """Send unified trade-fill embed (Action, Ticker, Size, Price, Total) via notifier."""
        await self._ensure_session()

        fill_px = alert.fill_price_cents if alert.fill_price_cents is not None else alert.price_cents
        total_usd = alert.cost_cents / 100.0
        await notify_trade_fill_discord(
            venue="Kalshi",
            action=alert.action,
            side=alert.side,
            ticker=alert.ticker,
            size=alert.count,
            price_cents=int(fill_px),
            total_value_usd=total_usd,
            is_paper=alert.is_paper,
            consensus_score=alert.consensus_score,
            edge=alert.edge,
            category=alert.category or "",
        )

    async def send_arbitrage_alert(self, alert: ArbitrageAlert):
        """Send a high-priority gold arbitrage alert with a user ping."""
        await self._ensure_session()

        total_cost = alert.yes_cost + alert.no_cost
        net_profit = 100 - total_cost   # guaranteed cents profit per contract

        mode_note = "📄 PAPER SIMULATION" if alert.is_paper else "💵 LIVE — REAL MONEY DEPLOYED"

        embed = {
            "title": "💰 ARBITRAGE OPPORTUNITY LOCKED 💰",
            "color": 0xF1C40F,
            "fields": [
                {"name": "Market",                  "value": f"> {alert.ticker}",         "inline": False},
                {"name": "Total Cost",              "value": f"{total_cost}¢",            "inline": True},
                {"name": "Guaranteed Payout",       "value": "$1.00",                     "inline": True},
                {"name": "Net Profit per Contract", "value": f"{net_profit}¢",            "inline": True},
                {"name": "Quantity",                "value": f"{alert.quantity} contracts","inline": True},
                {"name": "Mode",                    "value": mode_note,                   "inline": True},
            ],
            "footer": {"text": "⚡ Phase 0 Arbitrage Sniper — risk-free execution"},
            "timestamp": datetime.utcnow().isoformat() + "Z",
        }

        # Build ping string: mention user if ID is configured, else @everyone
        ping = f"<@{config.DISCORD_USER_ID}>" if config.DISCORD_USER_ID else "@everyone"
        payload = {"content": ping, "embeds": [embed]}

        try:
            async with self._post_masked(payload, timeout=5) as resp:
                if resp.status not in (200, 204):
                    logger.warning("Discord arbitrage alert failed: HTTP %d", resp.status)
        except Exception as exc:
            logger.warning("Discord arbitrage alert error: %s", exc)

    async def send_loss(self, alert: LossAlert):
        """Send loss/warning alert. Never sends credentials."""
        await self._ensure_session()
        color = 0xFF0000 if alert.severity == "critical" else 0xFFAA00
        emoji = "🚨" if alert.severity == "critical" else "⚠️"
        safe_message = _redact_secrets(alert.message, max_len=1900)

        embed = {
            "title": f"{emoji} {alert.alert_type.replace('_', ' ').title()}",
            "description": safe_message,
            "color": color,
            "timestamp": datetime.utcnow().isoformat() + "Z",
        }

        try:
            payload = {"embeds": [embed]}
            async with self._post_masked(payload, timeout=5) as resp:
                if resp.status not in (200, 204):
                    logger.warning("Discord loss alert failed: HTTP %d", resp.status)
        except Exception as exc:
            logger.warning("Discord loss alert error: %s", exc)

    async def send_general(self, message: str):
        """Send a simple text notification. Never sends credentials."""
        await self._ensure_session()
        safe = _redact_secrets(message, max_len=1900)
        try:
            payload = {"content": safe}
            async with self._post_masked(payload, timeout=5) as resp:
                if resp.status not in (200, 204):
                    logger.warning("Discord general alert failed: HTTP %d", resp.status)
        except Exception as exc:
            logger.warning("Discord general alert error: %s", exc)

    async def send_security_alert(self, message: str):
        """
        High-priority security alert with a Discord ping tag.

        Used for guardrails like Maximum Order Value blocking.
        """
        await self._ensure_session()
        ping_tag = "@here" if getattr(config, "DISCORD_PANIC_USE_HERE", False) else "@everyone"
        ping = ping_tag

        safe_msg = _redact_secrets(message or "", max_len=1900)
        embed = {
            "title": "🛡️ SECURITY GUARD",
            "description": safe_msg or "—",
            "color": 0xFFA500,
            "footer": {"text": f"KalshiBot v{config.VERSION} — security hardening"},
            "timestamp": datetime.utcnow().isoformat() + "Z",
        }
        payload = {"content": ping, "embeds": [embed]}
        try:
            async with self._post_masked(payload, timeout=5) as resp:
                if resp.status not in (200, 204):
                    logger.warning("Discord security alert failed: HTTP %d", resp.status)
        except Exception as exc:
            logger.warning("Discord security alert error: %s", exc)

    async def send_panic_alert(self, reason: str, pnl_snapshot: dict):
        """
        High-visibility "panic/flatline" alert.

        Sends a Discord ping (@everyone or @here) so phones buzz.
        Embed includes Total Equity and the trigger reason.
        """
        await self._ensure_session()

        total_equity_cents = pnl_snapshot.get("total_equity_cents")
        total_equity_dollars = None
        try:
            if total_equity_cents is not None:
                total_equity_dollars = float(total_equity_cents) / 100.0
        except Exception:
            total_equity_dollars = None

        ping_tag = "@here" if getattr(config, "DISCORD_PANIC_USE_HERE", False) else "@everyone"
        # Keep a tag in the message even if user mentions are configured.
        if config.DISCORD_USER_ID:
            ping = f"<@{config.DISCORD_USER_ID}> {ping_tag}"
        else:
            ping = ping_tag

        reason_safe = _redact_secrets(reason or "", max_len=900) or "—"
        equity_str = f"${total_equity_dollars:,.2f}" if total_equity_dollars is not None else "—"

        embed = {
            "title": "🚨 PANIC — Automatic Flatline",
            "description": "Bot detected a high-stakes risk event and is securing the portfolio.",
            "color": 0xFF0000,
            "fields": [
                {"name": "Trigger Reason", "value": reason_safe, "inline": False},
                {"name": "Total Equity", "value": equity_str, "inline": True},
            ],
            "footer": {"text": f"KalshiBot v{config.VERSION} — emergency liquidation guard"},
            "timestamp": datetime.utcnow().isoformat() + "Z",
        }

        payload = {"content": ping, "embeds": [embed]}
        payload = mask_obj(payload)
        try:
            async with self._post_masked(payload, timeout=5) as resp:
                if resp.status not in (200, 204):
                    logger.warning("Discord panic alert failed: HTTP %d", resp.status)
        except Exception as exc:
            logger.warning("Discord panic alert error: %s", exc)

    async def send_equity_milestone(self, total_equity_dollars: float, milestone_dollars: int):
        """Send high-energy celebratory Equity Milestone alert."""
        await self._ensure_session()
        msg = (
            "🎊 **EQUITY MILESTONE REACHED!** 🎊\n"
            f"**New Peak Equity:** ${total_equity_dollars:,.2f}\n"
            f"**Milestone:** ${milestone_dollars}\n"
            "The bot has officially climbed to a new level of capital. Strategy is scaling! 🚀"
        )
        try:
            payload = {"content": msg}
            async with self._post_masked(payload, timeout=5) as resp:
                if resp.status not in (200, 204):
                    logger.warning("Discord equity milestone alert failed: HTTP %d", resp.status)
        except Exception as exc:
            logger.warning("Discord equity milestone alert error: %s", exc)

    async def send_hourly_status(
        self,
        uptime_hours: float,
        cycle: int,
        balance_cents: int,
        signals_last_hour: int,
        orders_last_hour: int,
        orders_paper_last_hour: int,
        open_positions: int,
        is_paper: bool,
        last_error: Optional[str] = None,
        avg_slippage_cents: Optional[float] = None,
        avg_exec_delta_ms: Optional[float] = None,
        api_health: Optional[dict] = None,
    ):
        """Send hourly summary embed to Discord."""
        await self._ensure_session()
        mode = "📄 Paper" if is_paper else "💰 Live"
        h = int(uptime_hours)
        m = int((uptime_hours - h) * 60)
        uptime_str = f"{h}h {m}m"

        fields = [
            {"name": "Uptime", "value": uptime_str, "inline": True},
            {"name": "Cycle", "value": str(cycle), "inline": True},
            {"name": "Mode", "value": mode, "inline": True},
            {"name": "Balance", "value": f"${balance_cents / 100:.2f}", "inline": True},
            {"name": "Open positions", "value": str(open_positions), "inline": True},
            {"name": "Signals (last 1h)", "value": str(signals_last_hour), "inline": True},
            {"name": "Orders (last 1h)", "value": str(orders_last_hour), "inline": True},
            {"name": "Paper orders (last 1h)", "value": str(orders_paper_last_hour), "inline": True},
        ]

        # Performance & Execution (last 24h + API health)
        perf_lines = []
        if avg_slippage_cents is not None:
            perf_lines.append(f"**Avg Slippage:** {avg_slippage_cents:.2f}¢")
        else:
            perf_lines.append("**Avg Slippage:** —")
        if avg_exec_delta_ms is not None:
            perf_lines.append(f"**Execution Speed:** {avg_exec_delta_ms:.0f} ms avg Δ")
        else:
            perf_lines.append("**Execution Speed:** —")
        if api_health:
            g = api_health.get("gemini", {})
            q = api_health.get("groq", {})
            o = api_health.get("openrouter", {})
            perf_lines.append(
                f"**Gemini:** {g.get('status', '?')} | **Groq:** {q.get('status', '?')} | "
                f"**OpenRouter:** {o.get('status', '?')}"
            )
        else:
            perf_lines.append("**Health:** —")
        fields.append({"name": "📊 Performance & Execution", "value": "\n".join(perf_lines), "inline": False})

        if last_error:
            fields.append({"name": "⚠️ Last error", "value": _redact_secrets(last_error, max_len=500), "inline": False})

        embed = {
            "title": "⏱️ Hourly status",
            "color": 0x3498DB if is_paper else 0x2ECC71,
            "fields": fields,
            "footer": {"text": f"KalshiBot v{config.VERSION} — hourly heartbeat"},
            "timestamp": datetime.utcnow().isoformat() + "Z",
        }
        try:
            payload = {"embeds": [embed]}
            async with self._post_masked(payload, timeout=5) as resp:
                if resp.status not in (200, 204):
                    logger.warning("Discord hourly status failed: HTTP %d", resp.status)
        except Exception as exc:
            logger.warning("Discord hourly status error: %s", exc)

    async def send_market_close_report(
        self,
        total_pnl_cents: int,
        total_trades: int,
        avg_slippage_cents: Optional[float],
        avg_exec_delta_ms: Optional[float],
        best_trade_ticker: Optional[str],
        worst_slippage_ticker: Optional[str],
        claude_credit_balance: Optional[str] = None,
        gemini_calls_24h: int = 0,
        available_cents: Optional[int] = None,
        locked_cents: Optional[int] = None,
        total_equity_cents: Optional[int] = None,
        daily_yield_pct: Optional[float] = None,
    ):
        """Send daily Market Close Report (5 PM ET / 21:00 UTC) embed."""
        await self._ensure_session()

        pnl_str = f"${total_pnl_cents / 100:+.2f}" if total_pnl_cents != 0 else "$0.00"
        slip_str = f"{avg_slippage_cents:.2f}¢" if avg_slippage_cents is not None else "—"
        exec_str = f"{avg_exec_delta_ms:.0f} ms" if avg_exec_delta_ms is not None else "—"
        best_str = best_trade_ticker or "—"
        worst_str = worst_slippage_ticker or "—"
        gemini_str = str(gemini_calls_24h) if gemini_calls_24h >= 0 else "—"

        fields = [
            {"name": "💰 PnL (24h)", "value": pnl_str, "inline": True},
            {"name": "📊 Trades (24h)", "value": str(total_trades), "inline": True},
            {"name": "🛡️ Avg Slippage", "value": slip_str, "inline": True},
            {"name": "⚡ Avg Execution Δ", "value": exec_str, "inline": True},
            {"name": "🏆 Best Trade (edge)", "value": best_str[:50], "inline": True},
            {"name": "📉 Worst Slippage", "value": worst_str[:50], "inline": True},
        ]
        if available_cents is not None or locked_cents is not None or total_equity_cents is not None or daily_yield_pct is not None:
            cash_str = f"${available_cents / 100:.2f}" if available_cents is not None else "—"
            locked_str = f"${locked_cents / 100:.2f}" if locked_cents is not None else "—"
            equity_str = f"${total_equity_cents / 100:.2f}" if total_equity_cents is not None else "—"
            yield_str = f"{daily_yield_pct:+.2f}%" if daily_yield_pct is not None else "—"
            fields.append({
                "name": "👛 Wallet Watch",
                "value": (
                    f"**Available Cash:** {cash_str}\n"
                    f"**Locked Capital:** {locked_str}\n"
                    f"**Total Equity:** {equity_str}\n"
                    f"**Daily Yield %:** {yield_str}"
                ),
                "inline": False,
            })
        fields.append({
            "name": "🤖 API Context",
            "value": f"Gemini API calls (24h): {gemini_str}\nAPIs: Gemini Eye + Flash-Lite sniper, Brain, Groq/SF (Eye backup), OpenRouter (failover)",
            "inline": False,
        })

        embed = {
            "title": "📋 Market Close Report (5 PM ET)",
            "description": "24-hour summary — orders, P/L, slippage & execution.",
            "color": 0x9B59B6,
            "fields": fields,
            "footer": {"text": f"KalshiBot v{config.VERSION} — daily report"},
            "timestamp": datetime.utcnow().isoformat() + "Z",
        }
        try:
            payload = {"embeds": [embed]}
            async with self._post_masked(payload, timeout=5) as resp:
                if resp.status not in (200, 204):
                    logger.warning("Discord market close report failed: HTTP %d", resp.status)
        except Exception as exc:
            logger.warning("Discord market close report error: %s", exc)

    async def send_daily_summary(self, summary: dict):
        """
        Send a morning overnight summary embed.

        Expected keys (best-effort):
          - pnl_str, trades, win_rate_pct
          - cloud_savings_usd, primary_brain_successes, gemini_failover_triggers, neutral_timeout_skips
          - sniper_canceled, sniper_executed, sniper_efficiency
          - health: {pm2_status, ram_available_gb, observation_only_line, panic_events}
          - last_signals: list[{created_at,ticker,action,consensus_score}]
        """
        await self._ensure_session()

        pnl_str = summary.get("pnl_str", "—")
        trades = summary.get("trades", 0)
        win_rate_pct = summary.get("win_rate_pct")
        win_str = f"{win_rate_pct:.1f}%" if win_rate_pct is not None else "—"

        cloud_savings_usd = summary.get("cloud_savings_usd")
        if cloud_savings_usd is None:
            cloud_str = "—"
        else:
            cloud_str = f"${cloud_savings_usd:.2f}"

        sniper_canceled = summary.get("sniper_canceled", 0)
        sniper_executed = summary.get("sniper_executed", 0)
        sniper_eff = summary.get("sniper_efficiency")
        sniper_eff_str = f"{sniper_eff:.1%}" if sniper_eff is not None else "—"

        health = summary.get("health") or {}
        pm2_status = health.get("pm2_status", "—")
        ram_line = health.get("ram_line", "—")
        obs_line = health.get("observation_only_line", "Observation Only: —")
        panic_events = health.get("panic_events", "—")

        last_signals = summary.get("last_signals") or []
        last_lines: list[str] = []
        for r in last_signals[:3]:
            created = (r.get("created_at") or "").replace("T", " ")[:16]
            ticker = str(r.get("ticker") or "—")
            action = str(r.get("action") or "—")
            cs = r.get("consensus_score")
            try:
                cs_s = f"{float(cs):.3f}"
            except Exception:
                cs_s = str(cs)
            last_lines.append(f"`{created}` {ticker} {action} (score={cs_s})")

        embed_color = 0x2ECC71 if summary.get("pnl_cents", 0) >= 0 else 0xFF0000

        embed = {
            "title": "🌅 Overnight Summary (9 AM ET)",
            "description": "Overnight performance + resilience snapshot delivered automatically.",
            "color": embed_color,
            "fields": [
                {
                    "name": "📈 PnL (24h)",
                    "value": f"{pnl_str}\nTrades: {trades}\nWin rate: {win_str}",
                    "inline": False,
                },
                {
                    "name": "🧠 Brain (cloud)",
                    "value": (
                        f"Est. local savings: {cloud_str} (local LLM disabled)\n"
                        f"Strong brain signals: {summary.get('primary_brain_successes','—')}\n"
                        f"Failover triggers: {summary.get('gemini_failover_triggers','—')}\n"
                        f"Neutral timeouts: {summary.get('neutral_timeout_skips','—')}"
                    ),
                    "inline": False,
                },
                {
                    "name": "🛡️ Sniper Efficiency",
                    "value": (
                        f"Canceled by Sniper Guard: {sniper_canceled}\n"
                        f"Executed (orders placed): {sniper_executed}\n"
                        f"Efficiency: {sniper_eff_str}"
                    ),
                    "inline": False,
                },
                {
                    "name": "🧠 System Health",
                    "value": (
                        f"PM2 kalshibot-live: {pm2_status}\n"
                        f"{ram_line}\n"
                        f"Panic Events (24h): {panic_events}\n"
                        f"{obs_line}"
                    ),
                    "inline": False,
                },
                {
                    "name": "🧾 Last Trades (signals)",
                    "value": "\n".join(last_lines) if last_lines else "—",
                    "inline": False,
                },
            ],
            "footer": {"text": f"KalshiBot v{config.VERSION} — daily overnight report"},
            "timestamp": datetime.utcnow().isoformat() + "Z",
        }

        payload = {"embeds": [embed]}
        try:
            async with self._post_masked(payload, timeout=5) as resp:
                if resp.status not in (200, 204):
                    logger.warning("Discord daily summary failed: HTTP %d", resp.status)
        except Exception as exc:
            logger.warning("Discord daily summary error: %s", exc)


class AlertManager:
    """Discord-only alert coordinator."""

    def __init__(self):
        self.discord: Optional[DiscordAlerter] = None

        if config.DISCORD_WEBHOOK_URL:
            self.discord = DiscordAlerter(config.DISCORD_WEBHOOK_URL)
            logger.info("Discord alerting enabled")
        else:
            logger.info("Discord webhook not configured — alerts disabled")

    async def alert_trade(self, alert: TradeAlert):
        if self.discord:
            await self.discord.send_trade(alert)

    async def alert_arbitrage(self, alert: ArbitrageAlert):
        if self.discord:
            await self.discord.send_arbitrage_alert(alert)

    async def alert_loss(self, alert: LossAlert):
        if self.discord:
            await self.discord.send_loss(alert)

    async def alert_general(self, message: str):
        if self.discord:
            await self.discord.send_general(message)

    async def alert_budget_limit_reached(self) -> None:
        """Hard stop: OpenRouter+Gemini daily spend reached cap (resets 00:00 UTC)."""
        cap = float(config.DAILY_AI_SPEND_CAP_USD)
        msg = (
            f"🛑 Budget Guard Triggered (OpenRouter+Gemini ${cap:.2f}/day cap reached). "
            "Hibernation until 00:00 UTC."
        )
        await self.alert_general(msg)

    async def alert_security(self, message: str):
        if self.discord:
            await self.discord.send_security_alert(message)

    async def send_panic_alert(self, reason: str, pnl_snapshot: dict):
        if self.discord:
            await self.discord.send_panic_alert(reason=reason, pnl_snapshot=pnl_snapshot)

    async def alert_equity_milestone(self, total_equity_dollars: float, milestone_dollars: int):
        if self.discord:
            await self.discord.send_equity_milestone(total_equity_dollars, milestone_dollars)

    async def alert_startup(
        self,
        version: str,
        mode: str,
        model: str,
        kalshi_env: str,
        paper_trading: bool,
        symbols: Optional[list] = None,
    ):
        if self.discord:
            await self.discord.send_startup(
                version=version,
                mode=mode,
                model=model,
                kalshi_env=kalshi_env,
                paper_trading=paper_trading,
                symbols=symbols,
            )

    async def alert_tier_degraded(
        self,
        active_tier: int,
        source_name: str,
        minutes_on_tier: float,
    ):
        if self.discord:
            await self.discord.send_tier_degraded(
                active_tier=active_tier,
                source_name=source_name,
                minutes_on_tier=minutes_on_tier,
            )

    async def alert_hourly_status(
        self,
        uptime_hours: float,
        cycle: int,
        balance_cents: int,
        signals_last_hour: int,
        orders_last_hour: int,
        orders_paper_last_hour: int,
        open_positions: int,
        is_paper: bool,
        last_error: Optional[str] = None,
        avg_slippage_cents: Optional[float] = None,
        avg_exec_delta_ms: Optional[float] = None,
        api_health: Optional[dict] = None,
    ):
        if self.discord:
            await self.discord.send_hourly_status(
                uptime_hours=uptime_hours,
                cycle=cycle,
                balance_cents=balance_cents,
                signals_last_hour=signals_last_hour,
                orders_last_hour=orders_last_hour,
                orders_paper_last_hour=orders_paper_last_hour,
                open_positions=open_positions,
                is_paper=is_paper,
                last_error=last_error,
                avg_slippage_cents=avg_slippage_cents,
                avg_exec_delta_ms=avg_exec_delta_ms,
                api_health=api_health,
            )

    async def alert_daily_recap(self, data: dict):
        """Send Daily P&L Dashboard to Discord (formatted message from reporting data)."""
        if self.discord:
            from discord_dashboard import format_daily_pnl_dashboard, send_daily_recap_to_discord
            content = format_daily_pnl_dashboard(data)
            await send_daily_recap_to_discord(self.discord.webhook_url, content=content)

    async def alert_market_close_report(
        self,
        total_pnl_cents: int,
        total_trades: int,
        avg_slippage_cents: Optional[float],
        avg_exec_delta_ms: Optional[float],
        best_trade_ticker: Optional[str],
        worst_slippage_ticker: Optional[str],
        claude_credit_balance: Optional[str] = None,
        gemini_calls_24h: int = 0,
        available_cents: Optional[int] = None,
        locked_cents: Optional[int] = None,
        total_equity_cents: Optional[int] = None,
        daily_yield_pct: Optional[float] = None,
    ):
        if self.discord:
            await self.discord.send_market_close_report(
                total_pnl_cents=total_pnl_cents,
                total_trades=total_trades,
                avg_slippage_cents=avg_slippage_cents,
                avg_exec_delta_ms=avg_exec_delta_ms,
                best_trade_ticker=best_trade_ticker,
                worst_slippage_ticker=worst_slippage_ticker,
                claude_credit_balance=claude_credit_balance,
                gemini_calls_24h=gemini_calls_24h,
                available_cents=available_cents,
                locked_cents=locked_cents,
                total_equity_cents=total_equity_cents,
                daily_yield_pct=daily_yield_pct,
            )

    async def alert_daily_summary(self, summary: dict):
        """Send the morning overnight summary embed."""
        if self.discord:
            await self.discord.send_daily_summary(summary=summary)

    async def close(self):
        if self.discord:
            await self.discord.close()


if __name__ == "__main__":
    asyncio.run(
        AlertManager().alert_trade(
            TradeAlert(
                ticker="TEST-50",
                side="yes",
                count=5,
                price_cents=42,
                consensus_score=0.73,
                cost_cents=210,
                edge=0.08,
            )
        )
    )
    print("Alert sent!")
