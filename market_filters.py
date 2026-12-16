"""
market_filters.py — Parlay / MVE / multi-leg junk detection (shared with bot + tools).

Aligned with ``KalshiBot._filter_markets`` parlay skip: tickers whose prefix is one of
``KXMVE``, ``KXMVEC``, or ``KXMVES`` are multi-variable / parlay products on Kalshi.

Map builder (``scripts/map_builder.py``) also enforces **strict crypto-only** inclusion
(ticker series + title keywords) — Kalshi ``category`` tags are not trusted (e.g. NBA
under \"Crypto\").

Map builder additionally drops markets whose title/subtitle look like comma-joined
or multi-clause parlays (e.g. multiple \"yes …\" legs).
"""

from __future__ import annotations

import re
from typing import Any

# Same tuple as bot.py (Kalshi MVE / parlay series)
PARLAY_TICKER_PREFIXES: tuple[str, ...] = ("KXMVE", "KXMVEC", "KXMVES")


def ticker_is_parlay_mve(ticker: str) -> bool:
    """True if ``ticker`` is a Kalshi parlay / MVE product (prefix match)."""
    u = (ticker or "").strip().upper()
    return any(u.startswith(p) for p in PARLAY_TICKER_PREFIXES)


_MULTI_LEG_WORDS = re.compile(
    r"\b(parlay|multi-?leg|same-?game|cross-?game|combo|sgp)\b",
    re.IGNORECASE,
)


def text_suggests_multi_leg_parlay(title: str, subtitle: str = "") -> bool:
    """
    True if title/subtitle resemble a multi-leg or comma-chained parlay, not a
    single binary question (e.g. \"Will Bitcoin be above $60k\").
    """
    t = (title or "").strip()
    s = (subtitle or "").strip()
    blob = f"{t}\n{s}"
    low = blob.lower()

    if _MULTI_LEG_WORDS.search(blob):
        return True

    # Explicit chained yes-legs: "yes A, yes B" / ", yes Team…"
    if re.search(r",\s*yes\s", low):
        return True
    if low.count(" yes ") >= 2:
        return True

    # Many comma-separated clauses (lists of teams/outcomes) — allow 1 comma (e.g. "$60,000")
    if t.count(",") >= 2 and low.count("yes") >= 2:
        return True

    # Semicolon-separated legs (some parlay copy uses ";")
    if ";" in t and low.count("yes") >= 2:
        return True

    return False


# Kalshi directional crypto series (prefix whitelist for map builder; aligned with bot._is_crypto_market)
STRICT_CRYPTO_TICKER_PREFIXES: tuple[str, ...] = (
    "KXBTC",
    "KXETH",
    "KXSOL",
    "KXXRP",
    "KXDOGE",
    "KXBTCD",
    "KXUPDOWN",
    "KXBTC15M",
    "KXETH15M",
    "KXSOL15M",
)

# Title/subtitle: explicit crypto asset names (word boundaries where possible)
_STRICT_CRYPTO_TITLE = re.compile(
    r"\b("
    r"bitcoin|ethereum|solana|dogecoin|ripple|cryptocurrency|crypto\s+currency"
    r"|btc\b|eth\b|sol\b|xrp\b|doge\b"
    r")\b",
    re.IGNORECASE,
)


def is_strict_crypto_map_builder_market(m: Any) -> bool:
    """
    True only for **directional cryptocurrency** markets (ticker series or clear title copy).

    Does **not** use Kalshi ``category`` — tags can mislabel sports/pop culture as Crypto.
    """
    ticker = (getattr(m, "ticker", "") or "").strip().upper()
    title = getattr(m, "title", "") or ""
    subtitle = getattr(m, "subtitle", "") or ""
    blob = f"{title}\n{subtitle}"

    if any(ticker.startswith(p) for p in STRICT_CRYPTO_TICKER_PREFIXES):
        return True

    # Hourly / daily crypto event tickers (same heuristics as ``KalshiBot._is_crypto_market``)
    if ticker.endswith("15M") and any(x in ticker for x in ("BTC", "ETH", "SOL")):
        return True
    if ticker.endswith("D") and any(c in ticker for c in ("BTC", "ETH", "SOL", "XRP", "DOGE")):
        return True

    # Embedded series tokens (e.g. rare layouts)
    if any(seg in ticker for seg in ("KXBTC", "KXETH", "KXSOL", "KXXRP", "KXDOGE", "KXBTCD")):
        return True

    if _STRICT_CRYPTO_TITLE.search(blob):
        return True

    return False


def passes_map_builder_single_event_filters(m: Any) -> bool:
    """
    For ``scripts/map_builder.py``: strict crypto-only, then parlay/MVE, then multi-leg text.
    """
    if not is_strict_crypto_map_builder_market(m):
        return False
    ticker = getattr(m, "ticker", "") or ""
    if ticker_is_parlay_mve(ticker):
        return False
    title = getattr(m, "title", "") or ""
    subtitle = getattr(m, "subtitle", "") or ""
    if text_suggests_multi_leg_parlay(title, subtitle):
        return False
    return True
