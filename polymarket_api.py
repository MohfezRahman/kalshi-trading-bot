"""
polymarket_api.py — Polymarket Gamma (discovery) + CLOB (order books)

- Gamma HTTP API is queried with httpx.AsyncClient (async-native).
- py-clob-client is synchronous; calls run in asyncio.to_thread behind a semaphore.
- Rate limits: bounded concurrency + small delay between Gamma calls.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

import httpx

import config

logger = logging.getLogger(__name__)


def _strip_host(url: str) -> str:
    return (url or "").strip().rstrip("/")


@dataclass
class PolymarketTopOfBook:
    """Top of CLOB in dollars (0–1 per share)."""

    token_id: str
    best_bid: Optional[float]
    best_ask: Optional[float]
    bid_size: float = 0.0
    ask_size: float = 0.0


@dataclass
class PolymarketTokenPair:
    """Yes/No outcome token ids for a binary market."""

    condition_id: str
    slug: str
    question: str
    yes_token_id: str
    no_token_id: str
    raw: dict


def parse_clob_token_ids(market: dict) -> Optional[tuple[str, str]]:
    """Return (yes_token_id, no_token_id) from a Gamma market dict."""
    raw = market.get("clobTokenIds")
    if raw is None:
        return None
    try:
        ids = json.loads(raw) if isinstance(raw, str) else list(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(ids, list) or len(ids) < 2:
        return None
    return str(ids[0]), str(ids[1])


def create_polymarket_clob_client() -> Any:
    """
    Level-0 (read-only) when keys missing; Level-2 when POLY_PRIVATE_KEY + API creds set.
    chain_id defaults to Polygon mainnet (137) per Polymarket CLOB.
    """
    from py_clob_client.client import ClobClient
    from py_clob_client.clob_types import ApiCreds

    host = _strip_host(config.POLY_CLOB_HOST)
    pk = (config.POLY_PRIVATE_KEY or "").strip()
    key_ok = bool(pk) and pk not in config._PLACEHOLDER_KEYS
    api_ok = all(
        bool(x) and str(x).strip() not in config._PLACEHOLDER_KEYS
        for x in (config.POLY_API_KEY, config.POLY_API_SECRET, config.POLY_API_PASSPHRASE)
    )

    if key_ok:
        try:
            from eth_account import Account

            Account.from_key(pk)
        except Exception as exc:
            logger.warning("POLY_PRIVATE_KEY present but not a valid hex key: %s", exc)
            key_ok = False

    if key_ok and api_ok:
        creds = ApiCreds(
            api_key=config.POLY_API_KEY.strip(),
            api_secret=config.POLY_API_SECRET.strip(),
            api_passphrase=config.POLY_API_PASSPHRASE.strip(),
        )
        funder = (config.POLY_ADDRESS or "").strip() or None
        return ClobClient(
            host,
            chain_id=int(config.POLY_CHAIN_ID),
            key=pk,
            creds=creds,
            signature_type=0,
            funder=funder,
        )

    if key_ok and not api_ok:
        # L1: signer without API creds (some endpoints)
        return ClobClient(host, chain_id=int(config.POLY_CHAIN_ID), key=pk)

    return ClobClient(host)


class PolymarketAPI:
    """
    Async facade: Gamma search + CLOB order books with rate limiting.
    """

    def __init__(self) -> None:
        self._gamma_host = _strip_host(config.POLY_GAMMA_HOST)
        self._clob = create_polymarket_clob_client()
        self._clob_sem = asyncio.Semaphore(max(1, int(config.POLY_ARB_CLOB_CONCURRENCY)))
        self._gamma_sem = asyncio.Semaphore(max(1, min(6, int(config.POLY_ARB_MAX_GAMMA_REQUESTS_PER_CYCLE))))
        self._gamma_delay = 0.12
        self._last_gamma_ts = 0.0

    async def _gamma_throttle(self) -> None:
        now = time.monotonic()
        wait = self._gamma_delay - (now - self._last_gamma_ts)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_gamma_ts = time.monotonic()

    async def gamma_public_search(self, query: str, limit_per_type: int = 8) -> list[dict]:
        """Flatten markets from search events (Gamma public-search)."""
        q = (query or "").strip()
        if len(q) < 3:
            return []
        async with self._gamma_sem:
            await self._gamma_throttle()
            try:
                async with httpx.AsyncClient(timeout=25.0) as client:
                    r = await client.get(
                        f"{self._gamma_host}/public-search",
                        params={"q": q, "limit_per_type": limit_per_type},
                    )
                    r.raise_for_status()
                    data = r.json()
            except Exception as exc:
                logger.debug("Gamma public-search failed q=%r: %s", q[:80], exc)
                return []

        out: list[dict] = []
        for ev in data.get("events") or []:
            ev_title = ev.get("title") or ""
            for m in ev.get("markets") or []:
                if isinstance(m, dict):
                    m = dict(m)
                    m["_event_title"] = ev_title
                    out.append(m)
        return out

    async def gamma_market_by_numeric_id(self, market_id: str) -> Optional[dict]:
        mid = (market_id or "").strip()
        if not mid.isdigit():
            return None
        async with self._gamma_sem:
            await self._gamma_throttle()
            try:
                async with httpx.AsyncClient(timeout=25.0) as client:
                    r = await client.get(f"{self._gamma_host}/markets/{mid}")
                    r.raise_for_status()
                    return r.json()
            except Exception as exc:
                logger.debug("Gamma markets/%s failed: %s", mid, exc)
                return None

    async def gamma_market_by_slug(self, slug: str) -> Optional[dict]:
        slug = (slug or "").strip().strip("/")
        if not slug:
            return None
        async with self._gamma_sem:
            await self._gamma_throttle()
            try:
                async with httpx.AsyncClient(timeout=25.0) as client:
                    r = await client.get(
                        f"{self._gamma_host}/markets",
                        params={"slug": slug, "limit": 1},
                    )
                    r.raise_for_status()
                    rows = r.json()
            except Exception as exc:
                logger.debug("Gamma markets?slug= failed %r: %s", slug, exc)
                return None
        if isinstance(rows, list) and rows:
            return rows[0]
        return None

    def _sync_order_book_top(self, token_id: str) -> PolymarketTopOfBook:
        try:
            ob = self._clob.get_order_book(token_id)
        except Exception as exc:
            logger.debug("CLOB get_order_book failed token=%s…: %s", token_id[:12], exc)
            return PolymarketTopOfBook(token_id=token_id, best_bid=None, best_ask=None)

        bids = list(ob.bids or [])
        asks = list(ob.asks or [])
        bb = float(bids[0].price) if bids else None
        ba = float(asks[0].price) if asks else None
        bs = float(bids[0].size) if bids else 0.0
        a_s = float(asks[0].size) if asks else 0.0
        return PolymarketTopOfBook(
            token_id=token_id,
            best_bid=bb,
            best_ask=ba,
            bid_size=bs,
            ask_size=a_s,
        )

    async def fetch_top_of_book(self, token_id: str) -> PolymarketTopOfBook:
        async with self._clob_sem:
            return await asyncio.to_thread(self._sync_order_book_top, token_id)

    async def fetch_both_sides(self, yes_token: str, no_token: str) -> tuple[PolymarketTopOfBook, PolymarketTopOfBook]:
        y, n = await asyncio.gather(
            self.fetch_top_of_book(yes_token),
            self.fetch_top_of_book(no_token),
        )
        return y, n

    def gamma_market_to_pair(self, m: dict) -> Optional[PolymarketTokenPair]:
        if m.get("closed"):
            return None
        if m.get("active") is False:
            return None
        if m.get("acceptingOrders") is False or m.get("accepting_orders") is False:
            return None
        if m.get("enableOrderBook") is False or m.get("enable_order_book") is False:
            return None
        parsed = parse_clob_token_ids(m)
        if not parsed:
            return None
        yes_tid, no_tid = parsed
        cid = m.get("conditionId") or m.get("condition_id") or ""
        slug = m.get("slug") or ""
        q = m.get("question") or ""
        return PolymarketTokenPair(
            condition_id=str(cid),
            slug=str(slug),
            question=str(q),
            yes_token_id=yes_tid,
            no_token_id=no_tid,
            raw=m,
        )

    # ── Live trading (L2 auth) ─────────────────────────────────────────────

    def _sync_collateral_balance_usd(self) -> float:
        """Return USDC collateral balance (exchange account) as float USD."""
        from py_clob_client.clob_types import AssetType, BalanceAllowanceParams

        self._clob.assert_level_2_auth()
        params = BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
        raw = self._clob.get_balance_allowance(params)
        div = float(getattr(config, "POLY_COLLATERAL_BALANCE_DIVISOR", 1_000_000.0)) or 1_000_000.0
        if isinstance(raw, dict):
            bal = raw.get("balance")
            if bal is not None:
                try:
                    return float(bal) / div
                except (TypeError, ValueError):
                    pass
        logger.debug("Unexpected Polymarket balance payload: %s", raw)
        return 0.0

    async def fetch_collateral_balance_usd(self) -> float:
        """Async wrapper for USDC balance check before live arb."""
        async with self._clob_sem:
            return await asyncio.to_thread(self._sync_collateral_balance_usd)

    def _sync_place_market_buy_usd(self, token_id: str, usd_amount: float) -> dict[str, Any]:
        """
        Sign and post a market-order BUY for a YES or NO outcome token.
        ``usd_amount`` is USDC notional (Polymarket ``MarketOrderArgs.amount`` for BUY).
        """
        from py_clob_client.clob_types import MarketOrderArgs, OrderType, PartialCreateOrderOptions

        if usd_amount <= 0:
            raise ValueError("usd_amount must be positive")
        self._clob.assert_level_2_auth()
        mo = MarketOrderArgs(
            token_id=str(token_id),
            amount=float(usd_amount),
            side="BUY",
            price=0.0,
            order_type=OrderType.FOK,
        )
        signed = self._clob.create_market_order(mo, options=PartialCreateOrderOptions())
        resp = self._clob.post_order(signed, orderType=OrderType.FOK)
        if isinstance(resp, dict):
            return resp
        # Some responses may be raw JSON already parsed
        return {"raw": resp}

    async def place_market_buy_usd(self, token_id: str, usd_amount: float) -> dict[str, Any]:
        """Async wrapper around signed market BUY (FOK)."""
        async with self._clob_sem:
            return await asyncio.to_thread(self._sync_place_market_buy_usd, token_id, usd_amount)


def kalshi_search_query_from_market(title: str, ticker: str, max_chars: int = 140) -> str:
    """
    Build a short Gamma search string from Kalshi metadata.
    Tickers are exchange-specific; titles carry semantic overlap with Polymarket copy.
    """
    t = (title or "").strip()
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"[\r\n\t]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) >= 12:
        return t[:max_chars]
    # Very short title: add series prefix from ticker
    series = (ticker or "").split("-")[0]
    combo = f"{series} {t}".strip()
    return combo[:max_chars]
