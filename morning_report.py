"""
morning_report.py — Daily operational Discord embed (balances, OpenRouter ping, map count).

Scheduled once per local day at MORNING_REPORT_HOUR_LOCAL in MORNING_REPORT_TIMEZONE.
Safe to call from the trading loop: all I/O is wrapped; failures are logged only.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

import config
from agents import openrouter_preflight_ping
from arb_agent import get_kalshi_polymarket_map
from notifier import notify_morning_report_discord
from polymarket_api import PolymarketAPI

logger = logging.getLogger(__name__)

_PROCESS_START_MONO: Optional[float] = None
_PROCESS_START_WALL_UTC: Optional[datetime] = None

_EC2_METADATA = "http://169.254.169.254/latest/meta-data/instance-id"


def mark_process_start() -> None:
    """Record process start for uptime (idempotent). Call once from bot main()."""
    global _PROCESS_START_MONO, _PROCESS_START_WALL_UTC
    if _PROCESS_START_MONO is not None:
        return
    _PROCESS_START_MONO = time.monotonic()
    _PROCESS_START_WALL_UTC = datetime.now(timezone.utc)


def _uptime_str() -> str:
    if _PROCESS_START_MONO is None:
        return "— (start not recorded)"
    secs = max(0.0, time.monotonic() - _PROCESS_START_MONO)
    s = int(secs)
    d, rem = divmod(s, 86400)
    h, rem = divmod(rem, 3600)
    m, sec = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    if h or parts:
        parts.append(f"{h}h")
    parts.append(f"{m}m {sec}s")
    return " ".join(parts)


def _safe_tz() -> ZoneInfo:
    raw = (getattr(config, "MORNING_REPORT_TIMEZONE", None) or "America/New_York").strip()
    try:
        return ZoneInfo(raw)
    except Exception:
        logger.warning("Invalid MORNING_REPORT_TIMEZONE=%r — using UTC", raw)
        return ZoneInfo("UTC")


def seconds_until_next_morning_report() -> float:
    """Wall-clock seconds until the next scheduled local morning hour."""
    tz = _safe_tz()
    hour = int(getattr(config, "MORNING_REPORT_HOUR_LOCAL", 8))
    hour = max(0, min(23, hour))
    now = datetime.now(tz)
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if now >= target:
        target += timedelta(days=1)
    delta = (target - now).total_seconds()
    return max(1.0, delta)


async def _aws_instance_id() -> str:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(2.0), trust_env=False) as client:
            r = await client.get(_EC2_METADATA)
            if r.status_code == 200 and (r.text or "").strip():
                return (r.text or "").strip()[:48]
    except Exception:
        pass
    return ""


def _count_map_links() -> int:
    try:
        m = get_kalshi_polymarket_map()
        return sum(1 for k in m if not str(k).startswith("_"))
    except Exception as exc:
        logger.debug("Morning report map count failed: %s", exc)
        return -1


async def build_morning_report_payload(kalshi_bot: Any) -> dict[str, str]:
    """
    Gather strings for Discord embed fields. Each subsection is isolated so one
    failure does not block others.
    """
    out: dict[str, str] = {}

    # System
    try:
        wall = _PROCESS_START_WALL_UTC
        wall_s = wall.strftime("%Y-%m-%d %H:%M:%S UTC") if wall else "—"
        iid = await _aws_instance_id()
        sys_line = (
            f"**Status:** System Online\n"
            f"**Uptime:** {_uptime_str()}\n"
            f"**Process started (UTC):** `{wall_s}`\n"
        )
        if iid:
            sys_line += f"**EC2 instance:** `{iid}`"
        else:
            sys_line += "**EC2 instance:** *not detected (OK on non-AWS)*"
        out["system"] = sys_line
    except Exception as exc:
        out["system"] = f"*(unavailable: {exc})*"

    # OpenRouter
    try:
        if not (getattr(config, "OPENROUTER_API_KEY", "") or "").strip():
            out["openrouter"] = "⚠️ No `OPENROUTER_API_KEY` — skipped"
        else:
            ok, err = await openrouter_preflight_ping()
            if ok:
                out["openrouter"] = "✅ Ping OK — API key accepted (scout completion)"
            else:
                out["openrouter"] = f"❌ Ping failed: `{err[:300]}`"
    except Exception as exc:
        out["openrouter"] = f"*(check failed: {exc})*"

    # Total equity (Kalshi + Polymarket; forced combined for Discord)
    try:
        bal = await kalshi_bot.client.get_balance()
        k_usd = float(bal) / 100.0
        fallback_poly = float(getattr(config, "POLY_COLLATERAL_FALLBACK_USD", 0.0) or 0.0)
        try:
            api = PolymarketAPI()
            p_usd = float(await api.fetch_collateral_balance_usd())
            if p_usd <= 0.0 and fallback_poly > 0.0:
                logger.warning("Morning report: Polymarket returned $0.00; forcing fallback $%.2f", fallback_poly)
                p_usd = fallback_poly
        except Exception as exc:
            p_usd = fallback_poly
            if p_usd > 0:
                logger.warning("Morning report: Polymarket unreachable; using fallback $%.2f (%s)", p_usd, exc)
        total = k_usd + p_usd
        if total <= 0.0:
            try:
                import pnl_tracker

                cached = float(pnl_tracker.get_last_known_good_equity_usd(floor_usd=100.0))
                if cached > 100.0:
                    total = cached
            except Exception:
                pass
        out["kalshi"] = f"${total:.2f} USD"
    except Exception as exc:
        try:
            import pnl_tracker

            cached = float(pnl_tracker.get_last_known_good_equity_usd(floor_usd=100.0))
            if cached > 100.0:
                out["kalshi"] = f"${cached:.2f} USD *(cached)*"
            else:
                out["kalshi"] = f"*(unavailable: {exc})*"
        except Exception:
            out["kalshi"] = f"*(unavailable: {exc})*"

    # Polymarket USDC
    try:
        api = PolymarketAPI()
        poly = await api.fetch_collateral_balance_usd()
        out["polymarket"] = f"${poly:.2f} USDC"
    except Exception as exc:
        out["polymarket"] = f"*(unavailable: {exc})*"

    # Map
    try:
        n = _count_map_links()
        if n < 0:
            out["maps"] = "*(could not read map)*"
        else:
            out["maps"] = f"**{n}** explicit ticker link(s) in `polymarket_kalshi_map.json`"
    except Exception as exc:
        out["maps"] = f"*(unavailable: {exc})*"

    return out


async def send_morning_report_safe(kalshi_bot: Any, *, force: bool = False) -> None:
    """
    Build and send the morning report via ``notifier.notify_morning_report_discord``.
    Never raises; logs warnings only.

    ``force=True`` (e.g. ``--test-morning-report``) sends even when
    ``MORNING_REPORT_ENABLED=false``.
    """
    if not force and not getattr(config, "MORNING_REPORT_ENABLED", True):
        logger.info("Morning report skipped (MORNING_REPORT_ENABLED=false)")
        return
    try:
        tz = _safe_tz()
        local_now = datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z")
        payload = await build_morning_report_payload(kalshi_bot)
        hr = int(getattr(config, "MORNING_REPORT_HOUR_LOCAL", 8))
        tz_name = getattr(config, "MORNING_REPORT_TIMEZONE", "America/New_York")
        await notify_morning_report_discord(
            schedule_label=f"{hr:02d}:00 {tz_name}",
            local_time_display=local_now,
            fields=payload,
        )
        logger.info("  ☀️ Morning report sent to Discord")
    except Exception as exc:
        logger.warning("Morning report send failed (non-fatal): %s", exc)
