"""
position_lots.py — FIFO cost basis for Kalshi YES/NO lots (realized P&L on sells).

Persists ``data/kalshi_position_lots.json``. Separate books for paper vs live.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent
LOTS_PATH = _ROOT / "data" / "kalshi_position_lots.json"


@dataclass
class RealizedKalshiRoundTrip:
    """Closed portion of a position (sell matched against prior buys, FIFO)."""

    ticker: str
    side: str  # "yes" | "no"
    contracts: int
    pnl_cents: int
    cost_basis_cents: int


def _ns(paper: bool) -> str:
    return "paper" if paper else "live"


def _default_book() -> dict[str, Any]:
    return {"paper": {}, "live": {}}


def load_book() -> dict[str, Any]:
    if not LOTS_PATH.exists():
        return _default_book()
    try:
        with open(LOTS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return _default_book()
        for k in ("paper", "live"):
            if k not in data or not isinstance(data[k], dict):
                data[k] = {}
        return data
    except Exception as exc:
        logger.warning("kalshi_position_lots.json read failed (%s) — reset", exc)
        return _default_book()


def save_book(book: dict[str, Any]) -> None:
    LOTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = LOTS_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(book, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, LOTS_PATH)


def _key(ticker: str, side: str) -> str:
    return f"{ticker.strip().upper()}|{side.lower()}"


def _consume_fifo_lots(
    lots: list[dict[str, Any]],
    sell_qty: int,
    sell_price_cents: int,
) -> tuple[int, int, int]:
    """
    Match sell against FIFO lots. Returns (realized_pnl_cents, cost_basis_cents, matched_qty).
    If lots are insufficient, only matched_qty is realized; remainder is ignored (short / sync gap).
    """
    remaining = sell_qty
    pnl = 0
    cost = 0
    matched = 0
    while remaining > 0 and lots:
        lot = lots[0]
        q = int(lot.get("qty", 0) or 0)
        pc = int(lot.get("price_cents", 0) or 0)
        if q <= 0:
            lots.pop(0)
            continue
        take = min(q, remaining)
        pnl += (sell_price_cents - pc) * take
        cost += pc * take
        matched += take
        remaining -= take
        lot["qty"] = q - take
        if lot["qty"] <= 0:
            lots.pop(0)
    if remaining > 0:
        logger.warning(
            "FIFO sell %s contracts exceeded tracked lots by %s — possible sync gap or short",
            sell_qty,
            remaining,
        )
    return pnl, cost, matched


def apply_kalshi_fill(
    ticker: str,
    action: str,
    side: str,
    count: int,
    price_cents: int,
    *,
    paper: bool,
) -> Optional[RealizedKalshiRoundTrip]:
    """
    Update FIFO lots after a fill. On **sell**, return realized P&L for the closed contracts
    (matched against prior buys). On **buy**, append lots and return None.

    ``count`` should be filled contracts (may be less than requested if partial).
    """
    if count <= 0:
        return None
    action_l = (action or "").strip().lower()
    side_l = (side or "").strip().lower()
    if action_l not in ("buy", "sell") or side_l not in ("yes", "no"):
        logger.debug("position_lots: skip odd action=%s side=%s", action, side)
        return None

    book = load_book()
    ns = _ns(paper)
    shelf = book.setdefault(ns, {})
    k = _key(ticker, side_l)
    lots: list[dict[str, Any]] = shelf.get(k)
    if lots is None:
        lots = []
        shelf[k] = lots

    if action_l == "buy":
        lots.append({"qty": int(count), "price_cents": int(price_cents)})
        save_book(book)
        return None

    # sell — realize against FIFO
    pnl_c, cost_c, matched = _consume_fifo_lots(lots, int(count), int(price_cents))
    if matched <= 0:
        save_book(book)
        return None
    save_book(book)
    roi_den = float(cost_c) if cost_c > 0 else 0.0
    # ROI uses matched cost basis only
    return RealizedKalshiRoundTrip(
        ticker=ticker,
        side=side_l,
        contracts=matched,
        pnl_cents=pnl_c,
        cost_basis_cents=cost_c,
    )


def realized_roi_pct(pnl_cents: int, cost_basis_cents: int) -> float:
    if cost_basis_cents > 0:
        return 100.0 * float(pnl_cents) / float(cost_basis_cents)
    return 0.0
