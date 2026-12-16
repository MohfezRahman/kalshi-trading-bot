"""
discord_bot_client.py — Discord bot interface for KalshiBot.

Listens for `!status` and replies with a nicely formatted Embed containing
the same JSON health payload that the HTTP `/health` endpoint returns.

Security: the bot only responds when the message author matches the
configured Discord user ID (config.DISCORD_USER_ID).
"""

import asyncio
import json
import logging
import os
from typing import Any, Dict, Optional

import aiohttp
import discord

import config


logger = logging.getLogger(__name__)


HEALTH_URL: str = f"http://localhost:{config.HEALTH_CHECK_PORT}/health"
OWNER_ID_STR: str = config.DISCORD_USER_ID.strip()
OWNER_ID_INT: Optional[int] = int(OWNER_ID_STR) if OWNER_ID_STR.isdigit() else None


async def fetch_health() -> Optional[Dict[str, Any]]:
    """Fetch the current /health JSON from the local HTTP endpoint."""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(HEALTH_URL, timeout=5) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    logger.warning("Health endpoint returned %s: %s", resp.status, text)
                    return None
                payload_text = await resp.text()
                return json.loads(payload_text)
    except Exception as exc:
        logger.warning("Error fetching health from %s: %s", HEALTH_URL, exc)
        return None


def _safe_health_for_discord(data: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of health data safe to send to Discord: only Gemini, Groq, OpenRouter."""
    out = {}
    for k in ("status", "cycle", "last_cycle_secs_ago", "stale_threshold_secs", "running", "paper_mode", "risk_halted", "failover"):
        if k in data:
            out[k] = data[k]
    gemini_raw = data.get("gemini") or {}
    out["gemini"] = {
        k: v
        for k, v in gemini_raw.items()
        if k in ("status", "model_flash", "model_pro", "model_eye", "model_sniper", "only_mode")
    }
    for key in ("groq", "openrouter"):
        if key in data:
            raw = data[key] or {}
            out[key] = {k: v for k, v in raw.items() if k != "last_error"}
    return out


def build_status_embed(data: Dict[str, Any]) -> discord.Embed:
    """Convert /health JSON into a Discord Embed. Only market/operational data, never credentials or error text."""
    safe = _safe_health_for_discord(data)
    status = safe.get("status", "UNKNOWN")
    running = safe.get("running")
    paper_mode = safe.get("paper_mode")
    risk_halted = safe.get("risk_halted")
    last_cycle_secs = safe.get("last_cycle_secs_ago")
    stale_threshold = safe.get("stale_threshold_secs")
    cycle = safe.get("cycle")

    gemini = safe.get("gemini") or {}
    groq = safe.get("groq") or {}
    openrouter = safe.get("openrouter") or {}

    # Color: green OK, orange if risk_halted, red if unhealthy
    if status != "OK":
        color = 0xFF0000
    elif risk_halted:
        color = 0xFFA500
    else:
        color = 0x00FF00

    embed = discord.Embed(
        title="KalshiBot Status",
        description=f"Status: **{status}**",
        color=color,
    )

    embed.add_field(
        name="Runtime",
        value=(
            f"Running: **{bool(running)}**\n"
            f"Paper mode: **{bool(paper_mode)}**\n"
            f"Risk halted: **{bool(risk_halted)}**"
        ),
        inline=False,
    )

    if cycle is not None or last_cycle_secs is not None:
        embed.add_field(
            name="Cycle",
            value=(
                f"Cycle #: **{cycle}**\n"
                f"Last cycle: **{last_cycle_secs}s** ago\n"
                f"Stale after: **{stale_threshold}s**"
            ),
            inline=False,
        )

    if gemini:
        embed.add_field(
            name="Gemini",
            value="```json\n" + json.dumps(gemini, indent=2) + "\n```",
            inline=False,
        )

    if groq:
        embed.add_field(
            name="Groq",
            value="```json\n" + json.dumps(groq, indent=2) + "\n```",
            inline=False,
        )

    if openrouter:
        embed.add_field(
            name="OpenRouter",
            value="```json\n" + json.dumps(openrouter, indent=2) + "\n```",
            inline=False,
        )

    return embed


class StatusBot(discord.Client):
    """Simple Discord client that listens for `!status` from the owner only."""

    async def on_ready(self) -> None:
        logger.info("Discord StatusBot connected as %s (ID: %s)", self.user, getattr(self.user, "id", "?"))

    async def on_message(self, message: discord.Message) -> None:
        # Ignore bots/self
        if message.author.bot:
            return

        content = (message.content or "").strip()
        if not content.lower().startswith("!status"):
            return

        logger.info(
            "Saw !status from author_id=%s (%s), expected_owner=%s",
            message.author.id, getattr(message.author, "name", "?"), OWNER_ID_INT,
        )

        # Security: only respond to the configured owner ID
        if OWNER_ID_INT is None or message.author.id != OWNER_ID_INT:
            logger.info(
                "Ignoring !status from non-owner: author_id=%s (expected %s)",
                message.author.id, OWNER_ID_INT,
            )
            return

        logger.info("Responding to !status from owner %s", message.author.id)
        await self._handle_status_command(message)

    async def _handle_status_command(self, message: discord.Message) -> None:
        await message.channel.trigger_typing()

        data = await fetch_health()
        if not data:
            await message.channel.send(
                "⚠️ Unable to fetch health from bot HTTP endpoint. Is the trading bot running?"
            )
            return

        embed = build_status_embed(data)
        await message.channel.send(embed=embed)


def main() -> None:
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit(
            "DISCORD_BOT_TOKEN is not set. Please add it to your .env and restart the Discord bot client."
        )
    if OWNER_ID_INT is None:
        raise SystemExit(
            "config.DISCORD_USER_ID is not a valid integer Discord user ID. "
            "Set DISCORD_USER_ID in .env to your numeric Discord ID."
        )

    logging.basicConfig(level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO))

    intents = discord.Intents.default()
    intents.message_content = True

    client = StatusBot(intents=intents)
    client.run(token)


if __name__ == "__main__":
    main()

