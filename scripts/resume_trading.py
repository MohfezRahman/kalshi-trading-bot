"""
resume_trading.py — manual "green light" signal for KalshiBot.

Write a fresh timestamp to `data/resume_signal.txt`.
bot.py watches that file and ends the 1-hour Observation Only lock
when the timestamp is recent.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import psutil

import config  # noqa: F401  # loads .env via config.py
from kalshi_api import KalshiClient


async def _is_safe_to_resume() -> bool:
    # 1) RAM guard (> 1.2GB available).
    available_gb = psutil.virtual_memory().available / (1024**3)
    if available_gb <= 1.2:
        return False

    # 2) Kalshi REST ping (get_balance works).
    client = KalshiClient()
    balance_cents = await client.get_balance()
    return isinstance(balance_cents, (int, float)) and balance_cents >= 0


def main() -> None:
    project_root = Path(__file__).resolve().parents[1]
    data_dir = project_root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    signal_path = data_dir / "resume_signal.txt"
    safe = False
    try:
        safe = asyncio.run(_is_safe_to_resume())
    except Exception:
        safe = False

    if not safe:
        try:
            signal_path.unlink(missing_ok=True)
        except Exception:
            pass
        print("❌ Still unsafe to resume. Check network/RAM.")
        return

    signal_path.write_text(str(time.time()), encoding="utf-8")
    print(f"Resume signal written → {signal_path}")


if __name__ == "__main__":
    main()

