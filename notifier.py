"""
notifier.py — lightweight Discord webhook helpers (non-blocking, fail-soft).

Used for cross-venue live arbitrage completion alerts, the daily morning
operational report, per-fill trade embeds, realized round-trip P&L, and
Daily/Weekly/Monthly equity P&L embeds. Does not replace `alerts.py`
(startup/trades/heartbeat); fail-soft when the webhook is unset or Discord is
unavailable.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

import config
from kalshi_api import OrderResult

logger = logging.getLogger(__name__)


def _kalshi_fill_summary(
    kr: OrderResult, kalshi_side: str, n_contracts: int, limit_cents: int
) -> str:
    """Human-readable Kalshi leg pricing from API response."""
    side = (kalshi_side or "").lower()
    yp = int(kr.yes_price or 0)
    fc = int(kr.filled_count or 0)
    st = kr.status or "?"
    if side == "yes":
        return (
            f"YES @ {yp}¢ limit (requested {limit_cents}¢) — "
            f"filled {fc}/{n_contracts} — status={st}"
        )
    no_c = max(0, 100 - yp)
    return (
        f"NO @ {no_c}¢ equivalent (yes_price={yp}¢, limit {limit_cents}¢) — "
        f"filled {fc}/{n_contracts} — status={st}"
    )


def _poly_fill_summary(p_res: dict[str, Any]) -> str:
    """Best-effort fill / price line from Polymarket CLOB post_order JSON."""
    if not isinstance(p_res, dict):
        return str(p_res)[:500]

    def _pick_price(obj: Any) -> Optional[str]:
        if not isinstance(obj, dict):
            return None
        for k in (
            "avgPrice",
            "avg_price",
            "price",
            "average_price",
            "marketPrice",
            "makerAmount",
            "takerAmount",
        ):
            v = obj.get(k)
            if v is not None and str(v).strip() != "":
                return f"{k}={v}"
        return None

    for key in ("order", "orders", "data"):
        nested = p_res.get(key)
        if isinstance(nested, dict):
            hit = _pick_price(nested)
            if hit:
                return hit
        if isinstance(nested, list) and nested and isinstance(nested[0], dict):
            hit = _pick_price(nested[0])
            if hit:
                return hit

    hit = _pick_price(p_res)
    if hit:
        return hit

    try:
        compact = json.dumps(p_res, default=str)[:450]
    except Exception:
        compact = str(p_res)[:450]
    return compact + ("…" if len(compact) >= 450 else "")


def _embed_color(k_ok: bool, p_ok: bool) -> int:
    if k_ok and p_ok:
        return 0x2ECC71  # green
    if k_ok or p_ok:
        return 0xF1C40F  # yellow — partial
    return 0xE74C3C  # red


async def notify_arbitrage_live_discord(
    *,
    kalshi_ticker: str,
    poly_slug: str,
    leg_usd: float,
    duration_seconds: float,
    completed_at_utc: datetime,
    kalshi_side: str,
    limit_price_cents: int,
    n_contracts: int,
    k_ok: bool,
    k_res: Any,
    p_ok: bool,
    p_res: Any,
) -> None:
    """
    POST a Discord embed summarizing a live two-leg arb attempt.

    No-op when ``DISCORD_WEBHOOK_URL`` is unset. Logs a warning on HTTP errors
    or network failure — never raises to callers.
    """
    url = (getattr(config, "DISCORD_WEBHOOK_URL", "") or "").strip()
    if not url:
        return

    title = "Cross-venue arbitrage (live)"
    if k_ok and p_ok:
        title = "✅ " + title + " — both legs returned"
    elif k_ok or p_ok:
        title = "⚠️ " + title + " — partial / review positions"
    else:
        title = "❌ " + title + " — both legs failed"

    ts = completed_at_utc.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    if k_ok and isinstance(k_res, OrderResult):
        kalshi_line = _kalshi_fill_summary(
            k_res, kalshi_side, n_contracts, limit_price_cents
        )
    elif k_ok:
        kalshi_line = str(k_res)[:400]
    else:
        kalshi_line = f"Error: {k_res!r}"[:500]

    if p_ok and isinstance(p_res, dict):
        poly_line = _poly_fill_summary(p_res)
    elif p_ok:
        poly_line = str(p_res)[:400]
    else:
        poly_line = f"Error: {p_res!r}"[:500]

    embed = {
        "title": title,
        "color": _embed_color(k_ok, p_ok),
        "fields": [
            {"name": "Kalshi ticker", "value": f"`{kalshi_ticker}`", "inline": True},
            {"name": "Polymarket slug", "value": f"`{poly_slug}`", "inline": True},
            {
                "name": "Bet size (per leg)",
                "value": f"${leg_usd:.2f} USDC / Kalshi ≥ ${leg_usd:.2f} notional",
                "inline": False,
            },
            {
                "name": "Execution",
                "value": f"Completed: `{ts}`\nDuration: `{duration_seconds:.2f}s`",
                "inline": False,
            },
            {
                "name": "Kalshi fill / price",
                "value": kalshi_line[:1024],
                "inline": False,
            },
            {
                "name": "Polymarket fill / response",
                "value": poly_line[:1024],
                "inline": False,
            },
        ],
        "footer": {"text": "KalshiBot · POLY_ARB_LIVE_LEG_USD"},
    }

    payload = {
        "username": "KalshiBot Arb",
        "embeds": [embed],
    }

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(12.0),
            trust_env=False,
        ) as client:
            r = await client.post(url, json=payload)
            if r.status_code >= 400:
                logger.warning(
                    "Discord arb webhook HTTP %s: %s",
                    r.status_code,
                    (r.text or "")[:240],
                )
    except Exception as exc:
        logger.warning("Discord arb webhook failed (non-fatal): %s", exc)


async def notify_morning_report_discord(
    *,
    schedule_label: str,
    local_time_display: str,
    fields: dict[str, str],
) -> None:
    """
    POST a Discord embed for the daily morning operational snapshot.

    No-op when ``DISCORD_WEBHOOK_URL`` is unset. Never raises.
    """
    url = (getattr(config, "DISCORD_WEBHOOK_URL", "") or "").strip()
    if not url:
        return

    embed = {
        "title": "☀️ Morning Report — KalshiBot",
        "description": (
            f"**Schedule:** `{schedule_label}`\n**Now (local):** `{local_time_display}`"
        ),
        "color": 0x3498DB,
        "fields": [
            {
                "name": "System health",
                "value": (fields.get("system") or "—")[:1024],
                "inline": False,
            },
            {
                "name": "OpenRouter API",
                "value": (fields.get("openrouter") or "—")[:1024],
                "inline": False,
            },
            {
                "name": "Total equity (USD)",
                "value": (fields.get("kalshi") or "—")[:1024],
                "inline": True,
            },
            {
                "name": "Polymarket USDC",
                "value": (fields.get("polymarket") or "—")[:1024],
                "inline": True,
            },
            {
                "name": "Kalshi↔Polymarket map",
                "value": (fields.get("maps") or "—")[:1024],
                "inline": False,
            },
        ],
        "footer": {"text": "KalshiBot · morning_report.py"},
    }
    payload = {
        "username": "KalshiBot Morning",
        "embeds": [embed],
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(15.0),
            trust_env=False,
        ) as client:
            r = await client.post(url, json=payload)
            if r.status_code >= 400:
                logger.warning(
                    "Discord morning report HTTP %s: %s",
                    r.status_code,
                    (r.text or "")[:240],
                )
    except Exception as exc:
        logger.warning("Discord morning report failed (non-fatal): %s", exc)


async def notify_pnl_report_discord(
    *,
    timeframe: str,
    start_balance: float,
    end_balance: float,
    net_profit: float,
    roi_pct: float,
) -> None:
    """
    POST a Discord embed for completed Daily / Weekly / Monthly equity P&L.

    ``timeframe`` should be ``Daily``, ``Weekly``, or ``Monthly`` (displayed as-is).
    Green embed when ``net_profit >= 0``, red otherwise. No-op when webhook unset.
    """
    url = (getattr(config, "DISCORD_WEBHOOK_URL", "") or "").strip()
    if not url:
        return

    profit = float(net_profit)
    color = 0x2ECC71 if profit >= 0 else 0xE74C3C
    sign = "+" if profit >= 0 else ""
    title = f"📊 P&L — {timeframe}"

    embed = {
        "title": title,
        "color": color,
        "fields": [
            {
                "name": "Starting equity",
                "value": f"${start_balance:,.2f}",
                "inline": True,
            },
            {
                "name": "Ending equity",
                "value": f"${end_balance:,.2f}",
                "inline": True,
            },
            {
                "name": "Net profit / loss",
                "value": f"{sign}${profit:,.2f}",
                "inline": False,
            },
            {
                "name": "ROI",
                "value": f"{roi_pct:+.4f}%",
                "inline": False,
            },
        ],
        "footer": {"text": "KalshiBot · Kalshi + Polymarket · pnl_tracker.py"},
    }
    payload = {
        "username": "KalshiBot P&L",
        "embeds": [embed],
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(15.0),
            trust_env=False,
        ) as client:
            r = await client.post(url, json=payload)
            if r.status_code >= 400:
                logger.warning(
                    "Discord P&L webhook HTTP %s: %s",
                    r.status_code,
                    (r.text or "")[:240],
                )
    except Exception as exc:
        logger.warning("Discord P&L webhook failed (non-fatal): %s", exc)


async def notify_trade_fill_discord(
    *,
    venue: str = "Kalshi",
    action: str,
    side: str,
    ticker: str,
    size: int,
    price_cents: Optional[int] = None,
    total_value_usd: float,
    is_paper: bool = False,
    consensus_score: Optional[float] = None,
    edge: Optional[float] = None,
    category: str = "",
    poly_slug: Optional[str] = None,
) -> None:
    """
    Every fill: Action (Buy/Sell), Ticker, Size, Price, Total Value.
    Paper = blue; live = orange-red (real money). No-op without webhook.
    """
    url = (getattr(config, "DISCORD_WEBHOOK_URL", "") or "").strip()
    if not url:
        return

    act = (action or "buy").strip().lower()
    sd = (side or "").strip().lower()
    action_label = f"{act.upper()} {sd.upper()}"

    if is_paper:
        color = 0x3498DB
        title = f"🧪 Trade fill — {venue} (paper)"
    else:
        color = 0xD35400
        title = f"💵 Trade fill — {venue} (live)"

    market_line = ticker
    if category and str(category).lower() == "politics":
        market_line = f"🏛️ {ticker}"
    elif any(x in ticker.upper() for x in ("BTC", "ETH", "SOL", "XRP")):
        market_line = f"⚡ {ticker}"

    price_line: str
    if venue.lower() == "polymarket" and price_cents is None:
        if size > 0:
            price_line = f"~${total_value_usd / float(size):.4f} / share (est.)"
        else:
            price_line = "—"
    elif price_cents is not None:
        price_line = f"{int(price_cents)}¢"
    else:
        price_line = "—"

    fields: list[dict[str, Any]] = [
        {"name": "Action", "value": action_label, "inline": True},
        {"name": "Ticker", "value": f"`{market_line}`", "inline": True},
        {"name": "Venue", "value": venue, "inline": True},
        {"name": "Size", "value": f"{int(size)} contracts", "inline": True},
        {"name": "Price", "value": price_line[:1024], "inline": True},
        {"name": "Total value", "value": f"${float(total_value_usd):,.2f}", "inline": True},
    ]
    if poly_slug:
        fields.append({"name": "Polymarket", "value": f"`{poly_slug}`", "inline": False})
    if consensus_score is not None:
        fields.append(
            {"name": "Consensus", "value": f"{float(consensus_score):.1%}", "inline": True}
        )
    if edge is not None:
        fields.append({"name": "Edge", "value": f"{float(edge):+.2%}", "inline": True})

    embed = {
        "title": title,
        "color": color,
        "fields": fields,
        "footer": {"text": "KalshiBot · trade fill"},
    }
    payload = {"username": "KalshiBot Trades", "embeds": [embed]}
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(12.0),
            trust_env=False,
        ) as client:
            r = await client.post(url, json=payload)
            if r.status_code >= 400:
                logger.warning(
                    "Discord trade-fill HTTP %s: %s",
                    r.status_code,
                    (r.text or "")[:240],
                )
    except Exception as exc:
        logger.warning("Discord trade-fill failed (non-fatal): %s", exc)


async def notify_trade_closed_discord(
    *,
    ticker: str,
    side: str,
    contracts: int,
    net_profit_usd: float,
    roi_pct: float,
    cost_basis_usd: float,
    is_paper: bool = False,
) -> None:
    """
    Realized P&L for a round-trip (FIFO-matched sell vs prior buys on same ticker/side).
    """
    url = (getattr(config, "DISCORD_WEBHOOK_URL", "") or "").strip()
    if not url:
        return

    profit = float(net_profit_usd)
    color = 0x2ECC71 if profit >= 0 else 0xE74C3C
    sign = "+" if profit >= 0 else ""
    mode = "paper" if is_paper else "live"
    title = f"✅ Trade closed — realized P&L ({mode})"

    embed = {
        "title": title,
        "color": color,
        "fields": [
            {"name": "Ticker", "value": f"`{ticker}`", "inline": True},
            {"name": "Side closed", "value": side.upper(), "inline": True},
            {"name": "Contracts", "value": str(int(contracts)), "inline": True},
            {"name": "Cost basis (FIFO)", "value": f"${cost_basis_usd:,.2f}", "inline": True},
            {"name": "Net profit / loss", "value": f"{sign}${profit:,.2f}", "inline": True},
            {"name": "ROI", "value": f"{roi_pct:+.4f}%", "inline": True},
        ],
        "footer": {"text": "KalshiBot · FIFO matched · position_lots.py"},
    }
    payload = {"username": "KalshiBot P&L", "embeds": [embed]}
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(12.0),
            trust_env=False,
        ) as client:
            r = await client.post(url, json=payload)
            if r.status_code >= 400:
                logger.warning(
                    "Discord trade-closed HTTP %s: %s",
                    r.status_code,
                    (r.text or "")[:240],
                )
    except Exception as exc:
        logger.warning("Discord trade-closed failed (non-fatal): %s", exc)
