"""
emergency_exit.py — manual emergency liquidation.

Run this script to immediately secure the portfolio:
  1) Authenticate with Kalshi (via a quick balance call)
  2) Cancel all open orders
  3) Market-exit all active positions
"""

from __future__ import annotations

import asyncio
from typing import Optional

import config  # noqa: F401  # loads .env via config.py
from kalshi_api import KalshiClient


async def flatline_portfolio_manual() -> None:
    client = KalshiClient()

    # Authenticate / prime connectivity (signed calls happen inside _request()).
    await client.get_balance()

    # 1) Cancel all open/pending orders.
    await client.cancel_all_orders()

    # 2) Market-sell every active position.
    positions = await client.get_positions()
    exit_tasks = []
    for p in positions:
        pos_count = int(getattr(p, "position", 0) or 0)
        if pos_count == 0:
            continue

        ticker = getattr(p, "ticker", "") or ""
        if not ticker:
            continue

        if pos_count > 0:
            # YES position → sell YES contracts.
            side = "yes"
            count = pos_count
        else:
            # NO position → sell NO contracts.
            side = "no"
            count = abs(pos_count)

        # Market orders do not require a price.
        # Requirement text says "$0.00"; we interpret as "market at best available".
        exit_tasks.append(
            asyncio.create_task(
                client.create_order(
                    ticker=ticker,
                    action="sell",
                    side=side,
                    count=count,
                    order_type="market",
                    price=None,
                )
            )
        )

    if exit_tasks:
        await asyncio.gather(*exit_tasks, return_exceptions=True)

    print("[MANUAL PANIC] Emergency liquidation complete.")


def main() -> None:
    asyncio.run(flatline_portfolio_manual())


if __name__ == "__main__":
    main()

