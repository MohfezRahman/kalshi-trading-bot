"""
price_feed.py — Tiered crypto price feed with automatic failover and recovery
=============================================================================

New in v2.  This module did not exist in v1.

v2 motivation
-------------
The March 14, 2026 incident exposed that v1's crypto AI prompts contained no
live price data.  When asked "Will ETH exceed $2,819?" the AI had no knowledge
that ETH was trading at $2,078 — a required 35.7% rally.  The only price
source was a CoinGecko REST call with a 90-second cache, called ad-hoc inside
agents.py and completely absent when the bot was under load.

v2 replaces that with a persistent, fault-tolerant, always-on price feed that:
  • Delivers sub-second ticks to every agent prompt for crypto markets
  • Survives network failures, geo-blocks, and API rate limits via automatic tier
    promotion and recovery
  • Produces a single normalized PriceTick format regardless of source

Three-tier architecture (highest → lowest priority)
----------------------------------------------------
  Tier 1  Binance WebSocket      wss://stream.binance.com — @bookTicker
          Latency: sub-millisecond | Cost: free | Auth: none

  Tier 2  CryptoCompare WebSocket  wss://streamer.cryptocompare.com/v2
          Latency: ~1 s | Cost: free API key | Auth: CRYPTOCOMPARE_API_KEY

  Tier 3  CoinGecko REST polling   https://api.coingecko.com/api/v3/simple/price
          Latency: 30 s poll | Cost: free / Demo key | Auth: optional

Observer / Manager pattern
--------------------------
  • PriceFeedManager owns all three feed objects and their lifecycles.
  • Subscribe to normalized ticks via manager.subscribe(callback).
  • Health monitor (every 0.1 s) detects stale/failed active feed and promotes
    the next tier — typically within 100–200 ms of failure detection.
  • All internal sleeps use an interruptible _sleep() helper (stop_ev-based)
    so manager.stop() always returns in < 1 s regardless of tier state.
  • Recovery loop (every 30 s) probes Tier 1; if it becomes healthy within 5 s,
    it is promoted back and the lower tier is stopped.
  • All tiers produce the same PriceTick dataclass — zero coupling to source.

Symbol guards (v2 standard)
----------------------------
  Every feed handler (_handle / _poll_once) guards against symbol contamination
  using a frozenset named _valid_symbols, constructed at __init__ time:
    • BinanceWebSocketFeed    : symbols in _BINANCE_SYMBOL_MAP ∩ subscribed
    • CryptoCompareWebSocketFeed : frozenset of subscribed symbols (all valid)
    • CoinGeckoRESTFeed       : symbols in _CG_ID_MAP ∩ subscribed

  This prevents ticks for un-subscribed or un-mapped symbols from reaching
  the price cache or subscribers even if the upstream stream sends them.

Placeholder key guard
---------------------
  _PLACEHOLDER_KEYS = {"", "YOUR_KEY_HERE"}
  Tier 2 is enabled only when CRYPTOCOMPARE_API_KEY is not in _PLACEHOLDER_KEYS.
  This prevents spurious CryptoCompare connection attempts when the user has
  not yet replaced the template value in .env.

Bugs fixed since initial release
---------------------------------
  • Rate-limit sleep was non-interruptible: `asyncio.sleep(60)` in _poll_once
    ignored stop(), blocking shutdown for up to 60 s.  Fixed: interruptible
    asyncio.wait_for(stop_ev.wait(), timeout=60) pattern.
  • BinanceWebSocketFeed._handle only checked the global reverse-map, not the
    feed's own subscribed symbol set.  A BTC-only feed would emit BNB/ETH ticks.
    Fixed: `if symbol not in self._valid_symbols: return`
  • _smoke_test used bool(key) to gate Tier 2, allowing placeholder strings.
    Fixed: `key not in _PLACEHOLDER_KEYS` (same as module singleton).
  • Health monitor and recovery loop used asyncio.sleep(), which required
    task cancellation for clean shutdown.  Fixed: _sleep() cooperative helper.
  • CryptoCompare without API key no longer raises from the feed task; Tier 2 is
    marked FAILED and idles until stop, while PriceFeedManager failovers cleanly.
  • BaseFeed feed tasks log CRITICAL on any uncaught runner error and mark FAILED
    without propagating to the parent asyncio loop.

Usage (minimal)
---------------
  import asyncio
  from price_feed import PriceFeedManager

  async def main():
      mgr = PriceFeedManager(symbols=["BTC", "ETH", "SOL"])
      mgr.subscribe(lambda t: print(t))
      await mgr.start()
      await asyncio.sleep(60)
      await mgr.stop()

  asyncio.run(main())

Usage (context manager — recommended)
--------------------------------------
  async with PriceFeedManager(symbols=["BTC", "ETH"]) as mgr:
      mgr.subscribe(my_handler)
      await asyncio.sleep(300)

Usage (module singleton — used by agents.py)
--------------------------------------------
  from price_feed import price_feed_manager, get_live_price

  # In bot startup:
  await price_feed_manager.start()

  # In agents (zero-latency cache hit):
  price = await get_live_price("BTC")   # None if feed not started

Normalized output
-----------------
  PriceTick(symbol="BTC", price=72088.50, bid=72087.99, ask=72089.01,
            source="Binance_WS", timestamp_ms=1710000000000)

  Fields:
    symbol       — uppercase coin symbol ("BTC", "ETH", "SOL", "XRP", "DOGE")
    price        — mid-price (bid+ask)/2 for WS feeds; last-trade for REST
    bid          — best bid (0.0 for CoinGecko REST — REST does not provide bid)
    ask          — best ask (0.0 for CoinGecko REST)
    source       — "Binance_WS" | "CryptoCompare_WS" | "CoinGecko_REST"
    timestamp_ms — Unix epoch milliseconds (from upstream where available)

Smoke test
----------
  python price_feed.py
  # Runs a 30-second live test, printing every tick and a health summary every 5 s.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Dict, List, Optional

import aiohttp
import websockets
import websockets.exceptions

import config

logger = logging.getLogger("price_feed")


# ─── Normalized tick ─────────────────────────────────────────────────────────

@dataclass(frozen=True)
class PriceTick:
    """
    Single price observation from any source.
    Fields are identical regardless of which tier produced the tick.
    """
    symbol:       str    # "BTC", "ETH", "SOL", "XRP", "DOGE"
    price:        float  # mid-price or last-trade price in USD
    bid:          float  # best bid  (0.0 when source is REST-only)
    ask:          float  # best ask  (0.0 when source is REST-only)
    source:       str    # "Binance_WS" | "CryptoCompare_WS" | "CoinGecko_REST"
    timestamp_ms: int    # Unix epoch milliseconds

    def age_ms(self) -> int:
        """How many milliseconds old this tick is."""
        return int(time.time() * 1000) - self.timestamp_ms

    def __repr__(self) -> str:
        return (f"PriceTick({self.symbol}=${self.price:,.2f} "
                f"bid={self.bid:.2f} ask={self.ask:.2f} "
                f"src={self.source} age={self.age_ms()}ms)")


# ─── Enums ────────────────────────────────────────────────────────────────────

class FeedTier(int, Enum):
    BINANCE_WS        = 1   # Primary   — Binance public WebSocket stream
    CRYPTOCOMPARE_WS  = 2   # Secondary — CryptoCompare WebSocket (free key)
    COINGECKO_REST    = 3   # Fallback  — CoinGecko REST polling


class FeedStatus(str, Enum):
    STOPPED    = "stopped"    # not started / cleanly stopped
    CONNECTING = "connecting" # in the process of establishing a connection
    ACTIVE     = "active"     # receiving data within STALE_SECS
    STALE      = "stale"      # connected but no data for > STALE_SECS
    FAILED     = "failed"     # connection lost or repeated errors


# ─── Abstract base feed ───────────────────────────────────────────────────────

class BaseFeed(ABC):
    """
    Common lifecycle, backoff retry, health-check, and observer machinery.
    Subclasses only need to implement _connect_and_run().
    """

    tier:        FeedTier
    source_name: str
    STALE_SECS:  float = 2.0   # seconds without a tick before feed is "stale"
    MAX_BACKOFF: float = 60.0  # seconds

    def __init__(self, symbols: List[str]) -> None:
        self.symbols        = [s.upper() for s in symbols]
        self._status        = FeedStatus.STOPPED
        self._last_tick:    float = 0.0
        self._connect_start: float = 0.0   # monotonic time when CONNECTING began
        self._task:         Optional[asyncio.Task] = None
        self._stop_ev       = asyncio.Event()
        self._on_tick:      Optional[Callable[[PriceTick], None]] = None
        self.log            = logging.getLogger(f"price_feed.{self.source_name}")

    # ── Observer hook ──────────────────────────────────────────────────────────

    def set_on_tick(self, cb: Callable[[PriceTick], None]) -> None:
        """Set the single callback fired on every new tick."""
        self._on_tick = cb

    def _emit(self, tick: PriceTick) -> None:
        """Subclasses call this to publish a normalized PriceTick."""
        self._last_tick = time.monotonic()
        self._status    = FeedStatus.ACTIVE
        if self._on_tick:
            try:
                self._on_tick(tick)
            except Exception as exc:
                self.log.warning("on_tick callback raised: %s", exc)

    # ── Health ─────────────────────────────────────────────────────────────────

    @property
    def status(self) -> FeedStatus:
        if self._status == FeedStatus.ACTIVE:
            if time.monotonic() - self._last_tick >= self.STALE_SECS:
                return FeedStatus.STALE
        return self._status

    def is_healthy(self) -> bool:
        return self.status == FeedStatus.ACTIVE

    @property
    def secs_since_last_tick(self) -> float:
        return time.monotonic() - self._last_tick if self._last_tick else float("inf")

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    async def start(self) -> None:
        if self._task and not self._task.done():
            return  # already running
        self._stop_ev.clear()
        self._task = asyncio.ensure_future(self._run_with_backoff())
        self._task.add_done_callback(self._feed_task_done_callback)

    def _feed_task_done_callback(self, task: asyncio.Task) -> None:
        """If the feed task dies with an uncaught error, log and mark tier failed (never crash the manager)."""
        if task is not self._task:
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        except Exception as err:
            self.log.critical("feed task done-callback error: %s", err, exc_info=True)
            self._status = FeedStatus.FAILED
            return
        if exc is not None:
            self._status = FeedStatus.FAILED
            self.log.critical(
                "feed task exited with unhandled error — tier marked FAILED: %s",
                exc,
                exc_info=True,
            )

    async def stop(self) -> None:
        self._stop_ev.set()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await asyncio.wait_for(self._task, timeout=3.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        self._status = FeedStatus.STOPPED
        self.log.info("stopped.")

    async def _run_with_backoff(self) -> None:
        """Runs the reconnect loop; swallows stray exceptions so the asyncio task never ends with a bare raise."""
        try:
            await self._run_loop()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._status = FeedStatus.FAILED
            self.log.critical(
                "feed runner crashed — tier marked FAILED (failover can proceed): %s",
                exc,
                exc_info=True,
            )

    async def _run_loop(self) -> None:
        backoff = 1.0
        attempt = 0
        while not self._stop_ev.is_set():
            try:
                self._status        = FeedStatus.CONNECTING
                self._connect_start = time.monotonic()
                self.log.info("connecting (attempt %d)…", attempt + 1)
                await self._connect_and_run()
                backoff  = 1.0   # reset on clean exit
                attempt  = 0
            except asyncio.CancelledError:
                break
            except Exception as exc:
                attempt += 1
                self._status = FeedStatus.FAILED
                self.log.warning("connection error — %s. retry in %.1f s", exc, backoff)
                if self._stop_ev.is_set():
                    break
                # Interruptible sleep so stop() responds immediately
                try:
                    await asyncio.wait_for(self._stop_ev.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, self.MAX_BACKOFF)
        self._status = FeedStatus.STOPPED

    @abstractmethod
    async def _connect_and_run(self) -> None:
        """Establish connection and run until disconnected or stop_ev is set."""
        ...


# ─── Tier 1: Binance WebSocket ────────────────────────────────────────────────

# Binance combined stream uses lowercase symbol names in the URL,
# but returns uppercase "s" field in the message.
_BINANCE_SYMBOL_MAP: Dict[str, str] = {
    "BTC":  "BTCUSDT",  "ETH":  "ETHUSDT",  "SOL": "SOLUSDT",
    "XRP":  "XRPUSDT",  "DOGE": "DOGEUSDT", "BNB": "BNBUSDT",
    "ADA":  "ADAUSDT",  "AVAX": "AVAXUSDT", "DOT": "DOTUSDT",
    "MATIC":"MATICUSDT","LINK": "LINKUSDT",  "UNI": "UNIUSDT",
}
_BINANCE_REVERSE_MAP: Dict[str, str] = {v: k for k, v in _BINANCE_SYMBOL_MAP.items()}


class BinanceWebSocketFeed(BaseFeed):
    """
    Tier 1 — Binance public combined stream.
    Uses @bookTicker (real-time best bid/ask, highest frequency, no auth).

    Endpoint:
        wss://stream.binance.com:9443/stream?streams=btcusdt@bookTicker/ethusdt@bookTicker/…

    bookTicker message:
        {"stream":"btcusdt@bookTicker",
         "data": {"u":123,"s":"BTCUSDT","b":"72087.99","B":"0.5","a":"72088.01","A":"1.0"}}
    """
    tier        = FeedTier.BINANCE_WS
    source_name = "Binance_WS"
    STALE_SECS  = 2.0

    _BASE_WS = "wss://stream.binance.com:9443/stream"

    def __init__(self, symbols: List[str]) -> None:
        super().__init__(symbols)
        streams = "/".join(
            f"{_BINANCE_SYMBOL_MAP[s].lower()}@bookTicker"
            for s in self.symbols
            if s in _BINANCE_SYMBOL_MAP
        )
        self._uri = f"{self._BASE_WS}?streams={streams}"
        self._valid_symbols = {s for s in self.symbols if s in _BINANCE_SYMBOL_MAP}

    async def _connect_and_run(self) -> None:
        async with websockets.connect(
            self._uri,
            ping_interval=20,
            ping_timeout=5,
            close_timeout=3,
            open_timeout=3,
        ) as ws:
            self.log.info("connected — %d symbol streams active", len(self._valid_symbols))
            async for raw in ws:
                if self._stop_ev.is_set():
                    break
                self._handle(raw)

    def _handle(self, raw: str) -> None:
        try:
            outer = json.loads(raw)
            data  = outer.get("data", outer)  # combined stream wraps in {"stream":…,"data":…}

            sym_binance = data.get("s", "").upper()
            symbol      = _BINANCE_REVERSE_MAP.get(sym_binance)
            if not symbol or symbol not in self._valid_symbols:
                return

            bid = float(data.get("b") or 0)
            ask = float(data.get("a") or 0)
            if bid <= 0 and ask <= 0:
                return
            price = (bid + ask) / 2.0 if bid and ask else (bid or ask)

            self._emit(PriceTick(
                symbol       = symbol,
                price        = round(price, 8),
                bid          = bid,
                ask          = ask,
                source       = self.source_name,
                timestamp_ms = int(time.time() * 1000),
            ))
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            self.log.debug("parse error: %s  raw=%s…", exc, raw[:80])


# ─── Tier 2: CryptoCompare WebSocket ─────────────────────────────────────────

class CryptoCompareWebSocketFeed(BaseFeed):
    """
    Tier 2 — CryptoCompare Streamer v2 (free-tier API key required).
    Sign up at: https://www.cryptocompare.com/cryptopian/api-keys

    Subscribes to TYPE 5 (CCCAGG aggregate trade) for each symbol.
    Subscription format: "5~CCCAGG~BTC~USD"

    TYPE 5 response example:
        {"TYPE":"5","FROMSYMBOL":"BTC","TOSYMBOL":"USD",
         "PRICE":72088.5,"BID":72087.0,"OFFER":72089.0,"LASTUPDATE":1710000000}
    """
    tier        = FeedTier.CRYPTOCOMPARE_WS
    source_name = "CryptoCompare_WS"
    STALE_SECS  = 2.0

    _BASE_URI = "wss://streamer.cryptocompare.com/v2"

    def __init__(self, symbols: List[str], api_key: str = "") -> None:
        super().__init__(symbols)
        self._api_key      = api_key
        self._uri          = f"{self._BASE_URI}?api_key={api_key}" if api_key else self._BASE_URI
        # Frozenset of subscribed symbols for O(1) guard in _handle
        self._valid_symbols = frozenset(self.symbols)

    async def _connect_and_run(self) -> None:
        # Do not raise — a raised error would be caught by _run_loop, but repeated
        # retries would spam logs. Permanent misconfig: stay FAILED and idle until stop().
        if not self._api_key:
            self.log.critical(
                "CryptoCompare API key not configured — Tier 2 unavailable. "
                "Set CRYPTOCOMPARE_API_KEY in .env (free at cryptocompare.com). "
                "Waiting idle until feed stop (PriceFeedManager will failover)."
            )
            self._status = FeedStatus.FAILED
            await self._stop_ev.wait()
            return

        subs = [f"5~CCCAGG~{sym}~USD" for sym in self.symbols]

        async with websockets.connect(
            self._uri,
            ping_interval=30,
            ping_timeout=5,
            open_timeout=3,
        ) as ws:
            await ws.send(json.dumps({"action": "SubAdd", "subs": subs}))
            self.log.info("connected — subscribed to %s", subs)

            async for raw in ws:
                if self._stop_ev.is_set():
                    break
                self._handle(raw)

    def _handle(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
            if msg.get("TYPE") != "5":
                return
            sym = msg.get("FROMSYMBOL", "").upper()
            if sym not in self._valid_symbols:
                return
            price = float(msg.get("PRICE")  or 0)
            bid   = float(msg.get("BID")    or 0)
            ask   = float(msg.get("OFFER")  or 0)
            if price <= 0:
                return
            ts_s  = msg.get("LASTUPDATE", time.time())
            self._emit(PriceTick(
                symbol       = sym,
                price        = price,
                bid          = bid,
                ask          = ask,
                source       = self.source_name,
                timestamp_ms = int(float(ts_s) * 1000),
            ))
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            self.log.debug("parse error: %s", exc)


# ─── Tier 3: CoinGecko REST polling ───────────────────────────────────────────

# CoinGecko coin-ID → our internal symbol
_CG_ID_MAP: Dict[str, str] = {
    "BTC":   "bitcoin",       "ETH":  "ethereum",    "SOL":  "solana",
    "XRP":   "ripple",        "DOGE": "dogecoin",    "BNB":  "binancecoin",
    "ADA":   "cardano",       "AVAX": "avalanche-2", "DOT":  "polkadot",
    "MATIC": "matic-network", "LINK": "chainlink",   "UNI":  "uniswap",
    "LTC":   "litecoin",      "ATOM": "cosmos",      "NEAR": "near",
}
_CG_REVERSE: Dict[str, str] = {v: k for k, v in _CG_ID_MAP.items()}


class CoinGeckoRESTFeed(BaseFeed):
    """
    Tier 3 — CoinGecko Simple Price REST endpoint, polled every poll_interval seconds.

    Free tier  : no key, ~30 req/min — sufficient for 30 s polling.
    Demo key   : set COINGECKO_DEMO_API_KEY in .env for higher rate limits and
                 access to more obscure altcoins.
                 Get a free Demo key at: https://www.coingecko.com/en/api

    Note: bid and ask will be 0.0 (CoinGecko only provides last-trade price).
    """
    tier        = FeedTier.COINGECKO_REST
    source_name = "CoinGecko_REST"
    STALE_SECS  = 120.0   # generous: 30s interval + 90s grace

    _BASE_URL = "https://api.coingecko.com/api/v3/simple/price"

    def __init__(
        self,
        symbols: List[str],
        poll_interval: float = 30.0,
        demo_api_key: str = "",
    ) -> None:
        super().__init__(symbols)
        self._poll_interval = poll_interval
        self._demo_api_key  = demo_api_key
        # Build the CoinGecko ID list and matching valid-symbol guard (skip unknowns)
        self._cg_ids        = [_CG_ID_MAP[s] for s in self.symbols if s in _CG_ID_MAP]
        self._valid_symbols = frozenset(s for s in self.symbols if s in _CG_ID_MAP)
        unknown = [s for s in self.symbols if s not in _CG_ID_MAP]
        if unknown:
            self.log.warning("unknown symbols (no CoinGecko ID): %s", unknown)

    async def _connect_and_run(self) -> None:
        headers: Dict[str, str] = {"User-Agent": "KalshiBot/2.0"}
        if self._demo_api_key:
            headers["x-cg-demo-api-key"] = self._demo_api_key

        self.log.info(
            "starting poll loop (%.0f s interval, %d symbols)",
            self._poll_interval, len(self._cg_ids),
        )

        async with aiohttp.ClientSession(headers=headers) as session:
            while not self._stop_ev.is_set():
                await self._poll_once(session)
                # Interruptible sleep — responds to stop() without waiting full interval
                try:
                    await asyncio.wait_for(
                        self._stop_ev.wait(),
                        timeout=self._poll_interval,
                    )
                except asyncio.TimeoutError:
                    pass  # expected — just means it's time for the next poll

    async def _poll_once(self, session: aiohttp.ClientSession) -> None:
        params = {
            "ids":                  ",".join(self._cg_ids),
            "vs_currencies":        "usd",
            "include_last_updated_at": "true",
            "precision":            "full",
        }
        try:
            async with session.get(
                self._BASE_URL,
                params=params,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 429:
                    self.log.warning("rate limited — backing off 60 s")
                    try:
                        await asyncio.wait_for(self._stop_ev.wait(), timeout=60)
                    except asyncio.TimeoutError:
                        pass
                    return
                resp.raise_for_status()
                data = await resp.json()

            ts_ms = int(time.time() * 1000)
            for cg_id, info in data.items():
                symbol = _CG_REVERSE.get(cg_id)
                if not symbol or symbol not in self._valid_symbols:
                    continue
                price = float(info.get("usd") or 0)
                if price <= 0:
                    continue
                last_updated = info.get("last_updated_at")
                tick_ts_ms = int(last_updated * 1000) if last_updated else ts_ms
                self._emit(PriceTick(
                    symbol       = symbol,
                    price        = price,
                    bid          = 0.0,
                    ask          = 0.0,
                    source       = self.source_name,
                    timestamp_ms = tick_ts_ms,
                ))

        except aiohttp.ClientError as exc:
            self.log.warning("HTTP error: %s", exc)
        except Exception as exc:
            self.log.error("unexpected poll error: %s", exc)


# ─── PriceFeedManager ─────────────────────────────────────────────────────────

class PriceFeedManager:
    """
    Orchestrates the three-tier price feed with automatic failover and recovery.

    Failover  (health monitor, every 0.1 s):
        Active feed stale/failed → start next lower tier → switch active tier.

    Recovery  (recovery loop, every RECOVERY_SECS):
        On lower tier → probe Tier 1 → if healthy within 5 s → switch back.

    All ticks are normalized to PriceTick before dispatching to subscribers.
    Only the *active* tier's ticks reach subscribers; lower tiers run silently.

    Parameters
    ----------
    symbols               : list of coin symbols, e.g. ["BTC","ETH","SOL"]
    cryptocompare_api_key : free CryptoCompare key (leave "" to skip Tier 2)
    coingecko_demo_key    : free CoinGecko Demo key (optional; "" = anonymous)
    coingecko_poll_interval: REST polling cadence in seconds (default 30)
    enable_tier2          : set False to disable CryptoCompare entirely
    enable_tier3          : set False to disable CoinGecko REST entirely
    """

    HEALTH_CHECK_SECS   = 0.1   # how often to check active feed health
    RECOVERY_SECS       = 30.0  # how often to attempt Tier 1 recovery
    RECOVERY_PROBE_SECS = 5.0   # max wait for Tier 1 health after reconnect
    CONNECT_GRACE_SECS  = 3.0   # how long to give a feed to connect before it counts as failed

    def __init__(
        self,
        symbols: List[str],
        cryptocompare_api_key: str = "",
        coingecko_demo_key:    str = "",
        coingecko_poll_interval: float = 30.0,
        enable_tier2: bool = True,
        enable_tier3: bool = True,
    ) -> None:
        self.symbols = [s.upper() for s in symbols]

        # Build the feed map
        self._feeds: Dict[FeedTier, BaseFeed] = {
            FeedTier.BINANCE_WS: BinanceWebSocketFeed(symbols),
        }
        if enable_tier2:
            self._feeds[FeedTier.CRYPTOCOMPARE_WS] = CryptoCompareWebSocketFeed(
                symbols, api_key=cryptocompare_api_key,
            )
        if enable_tier3:
            self._feeds[FeedTier.COINGECKO_REST] = CoinGeckoRESTFeed(
                symbols,
                poll_interval=coingecko_poll_interval,
                demo_api_key=coingecko_demo_key,
            )

        # Wire each feed → tagged dispatch so we know which tier a tick came from
        for tier, feed in self._feeds.items():
            feed.set_on_tick(self._make_dispatcher(tier))

        self._active_tier:  FeedTier = FeedTier.BINANCE_WS
        self._price_cache:  Dict[str, PriceTick] = {}
        self._subscribers:  List[Callable[[PriceTick], None]] = []

        self._health_task:   Optional[asyncio.Task] = None
        self._recovery_task: Optional[asyncio.Task] = None
        self._running    = False
        self._mgr_stop_ev = asyncio.Event()  # set by stop() to wake all internal sleeps

        # Track when the active tier last changed — used by the bot to fire a
        # "Tier 2 prolonged" Discord alert when Binance WS stays down > 10 min.
        self._tier_changed_at: float = time.monotonic()

    # ── Observer interface ─────────────────────────────────────────────────────

    def subscribe(self, callback: Callable[[PriceTick], None]) -> None:
        """Register a callback fired on every normalized tick from the active tier."""
        if callback not in self._subscribers:
            self._subscribers.append(callback)
        logger.debug("subscriber registered — total %d", len(self._subscribers))

    def unsubscribe(self, callback: Callable[[PriceTick], None]) -> None:
        self._subscribers = [cb for cb in self._subscribers if cb is not callback]

    def get_price(self, symbol: str) -> Optional[PriceTick]:
        """Return the latest cached tick for *symbol*, or None if never received."""
        return self._price_cache.get(symbol.upper())

    def get_all_prices(self) -> Dict[str, PriceTick]:
        """Return a snapshot of all cached ticks."""
        return dict(self._price_cache)

    # ── Status ─────────────────────────────────────────────────────────────────

    @property
    def active_tier(self) -> FeedTier:
        return self._active_tier

    @property
    def active_source(self) -> str:
        return self._feeds[self._active_tier].source_name

    @property
    def is_running(self) -> bool:
        return self._running

    def secs_on_current_tier(self) -> float:
        """
        How many seconds the manager has been on the *current* active tier.
        Resets to 0 on every tier switch (failover or recovery).
        Use this to detect prolonged Tier-2/3 situations (e.g. > 600 s → alert).
        """
        return time.monotonic() - self._tier_changed_at

    def status_report(self) -> dict:
        """Return a human-readable dict with the health of every feed."""
        return {
            "active_tier":   self._active_tier.name,
            "active_source": self.active_source,
            "feeds": {
                tier.name: {
                    "status":           feed.status.value,
                    "secs_since_tick":  round(feed.secs_since_last_tick, 1),
                }
                for tier, feed in sorted(self._feeds.items())
            },
            "cached_symbols": sorted(self._price_cache.keys()),
        }

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        logger.info(
            "[PriceFeedManager] starting — symbols=%s  tiers=%s",
            self.symbols,
            [t.name for t in sorted(self._feeds.keys())],
        )

        self._mgr_stop_ev.clear()   # arm stop-event before spawning loops

        # Always start Tier 1 first; let health monitor handle failover
        await self._feeds[FeedTier.BINANCE_WS].start()
        self._active_tier = FeedTier.BINANCE_WS

        self._health_task   = asyncio.ensure_future(self._health_monitor_loop())
        self._recovery_task = asyncio.ensure_future(self._recovery_loop())
        logger.info("[PriceFeedManager] started → active Tier 1 (Binance_WS)")

    async def stop(self) -> None:
        self._running = False
        self._mgr_stop_ev.set()   # wake any _sleep() calls immediately
        for t in (self._health_task, self._recovery_task):
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
        for feed in self._feeds.values():
            await feed.stop()
        logger.info("[PriceFeedManager] fully stopped.")

    # ── Context manager ────────────────────────────────────────────────────────

    async def __aenter__(self) -> "PriceFeedManager":
        await self.start()
        return self

    async def __aexit__(self, *_) -> None:
        await self.stop()

    # ── Internal: tick dispatch ────────────────────────────────────────────────

    def _make_dispatcher(self, tier: FeedTier) -> Callable[[PriceTick], None]:
        """Closure that tags each tick with its originating tier."""
        def _dispatch(tick: PriceTick) -> None:
            # Only forward ticks from the currently active tier to subscribers
            if tier != self._active_tier:
                return
            self._price_cache[tick.symbol] = tick
            for cb in self._subscribers:
                try:
                    cb(tick)
                except Exception as exc:
                    logger.warning("subscriber raised: %s", exc)
        return _dispatch

    # ── Internal: interruptible sleep ─────────────────────────────────────────

    async def _sleep(self, secs: float) -> bool:
        """
        Sleep for up to *secs* seconds, but wake immediately if stop() is called.
        Returns True if the manager was stopped (caller should exit its loop).
        """
        try:
            await asyncio.wait_for(self._mgr_stop_ev.wait(), timeout=secs)
            return True   # stop was requested
        except asyncio.TimeoutError:
            return False  # normal timeout — keep running

    # ── Internal: health monitor ───────────────────────────────────────────────

    async def _health_monitor_loop(self) -> None:
        while self._running:
            if await self._sleep(self.HEALTH_CHECK_SECS):
                break
            try:
                await self._check_and_failover()
            except Exception as exc:
                logger.error("[PriceFeedManager] health monitor error: %s", exc)

    async def _check_and_failover(self) -> None:
        active_feed = self._feeds.get(self._active_tier)
        if not active_feed:
            return
        status = active_feed.status
        if status == FeedStatus.ACTIVE:
            return  # all good

        # Give a connecting feed its grace period before declaring it failed
        if status == FeedStatus.CONNECTING:
            elapsed = time.monotonic() - active_feed._connect_start
            if elapsed < self.CONNECT_GRACE_SECS:
                return  # still within the window — let it connect

        # Find the next enabled tier
        ordered = sorted(self._feeds.keys())
        current_idx = ordered.index(self._active_tier)

        for next_tier in ordered[current_idx + 1:]:
            next_feed = self._feeds[next_tier]
            logger.warning(
                "[PriceFeedManager] Tier %d (%s) is %s → failing over to Tier %d (%s)",
                self._active_tier, active_feed.source_name, status.value,
                next_tier, next_feed.source_name,
            )
            await next_feed.start()
            self._active_tier = next_tier
            self._tier_changed_at = time.monotonic()
            return

        logger.error(
            "[PriceFeedManager] ALL tiers exhausted — Tier %d (%s) status=%s, no fallback.",
            self._active_tier, active_feed.source_name, status.value,
        )

    # ── Internal: recovery loop ────────────────────────────────────────────────

    async def _recovery_loop(self) -> None:
        while self._running:
            # Wait before first probe so Tier 1 has a chance to fully connect
            if await self._sleep(self.RECOVERY_SECS):
                break
            try:
                await self._attempt_tier1_recovery()
            except Exception as exc:
                logger.error("[PriceFeedManager] recovery loop error: %s", exc)

    async def _attempt_tier1_recovery(self) -> None:
        if self._active_tier == FeedTier.BINANCE_WS:
            return  # already on Tier 1

        tier1 = self._feeds[FeedTier.BINANCE_WS]
        logger.info(
            "[PriceFeedManager] probing Tier 1 (Binance_WS) recovery "
            "(currently on Tier %d)…",
            self._active_tier,
        )

        await tier1.stop()
        if await self._sleep(0.5):   # brief settle; exit immediately if stop() called
            return
        await tier1.start()

        # Poll for up to RECOVERY_PROBE_SECS to see if Tier 1 becomes healthy
        poll_end = time.monotonic() + self.RECOVERY_PROBE_SECS
        while time.monotonic() < poll_end:
            if await self._sleep(0.2):   # interruptible probe tick
                return
            if tier1.is_healthy():
                prev_tier = self._active_tier
                self._active_tier = FeedTier.BINANCE_WS
                self._tier_changed_at = time.monotonic()
                logger.info(
                    "[PriceFeedManager] Tier 1 (Binance_WS) recovered — "
                    "promoted from Tier %d",
                    prev_tier,
                )
                # Optionally stop the now-demoted tier to conserve resources
                # (keep CoinGecko REST running as it's lightweight)
                demoted = self._feeds.get(prev_tier)
                if demoted and prev_tier != FeedTier.COINGECKO_REST:
                    await demoted.stop()
                return

        # Recovery failed — stop the probe and remain on current tier
        await tier1.stop()
        logger.warning(
            "[PriceFeedManager] Tier 1 recovery probe timed out — "
            "staying on Tier %d (%s)",
            self._active_tier,
            self._feeds[self._active_tier].source_name,
        )


# ─── Module-level shared instance ────────────────────────────────────────────

# Default symbols tracked by the bot
_DEFAULT_SYMBOLS = ["BTC", "ETH", "SOL", "XRP", "DOGE"]

_cc_key = getattr(config, "CRYPTOCOMPARE_API_KEY", "")
_PLACEHOLDER_KEYS = {"", "YOUR_KEY_HERE"}

price_feed_manager = PriceFeedManager(
    symbols                  = _DEFAULT_SYMBOLS,
    cryptocompare_api_key    = _cc_key,
    coingecko_demo_key       = getattr(config, "COINGECKO_DEMO_API_KEY", ""),
    coingecko_poll_interval  = float(getattr(config, "PRICE_FEED_POLL_INTERVAL", 30)),
    # Tier 2 enabled only when a real (non-placeholder) key is configured
    enable_tier2             = _cc_key not in _PLACEHOLDER_KEYS,
    enable_tier3             = True,
)


# ─── Convenience helper ───────────────────────────────────────────────────────

async def get_live_price(symbol: str) -> Optional[float]:
    """
    Single-symbol price lookup.
    Returns the latest price from the active feed tier, or None if unavailable.

    Used by agents.py as a drop-in replacement for _CryptoPriceCache.get().
    """
    sym = symbol.upper()
    tick = price_feed_manager.get_price(sym)
    if tick:
        return tick.price
    return None


# ─── Quick smoke test ─────────────────────────────────────────────────────────

async def _smoke_test(duration: int = 30) -> None:
    """
    Run the full three-tier feed for *duration* seconds and print every tick.
    Usage:  python price_feed.py
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)-25s %(message)s",
    )
    logger.info("=== PriceFeed smoke test — %d seconds ===", duration)

    tick_count = 0

    def on_tick(tick: PriceTick) -> None:
        nonlocal tick_count
        tick_count += 1
        print(f"  [{tick_count:>4}] {tick}")

    _test_cc_key = getattr(config, "CRYPTOCOMPARE_API_KEY", "")
    mgr = PriceFeedManager(
        symbols                 = ["BTC", "ETH", "SOL"],
        cryptocompare_api_key   = _test_cc_key,
        coingecko_demo_key      = getattr(config, "COINGECKO_DEMO_API_KEY", ""),
        coingecko_poll_interval = 15.0,   # faster for test
        enable_tier2            = _test_cc_key not in _PLACEHOLDER_KEYS,
        enable_tier3            = True,
    )
    mgr.subscribe(on_tick)

    async with mgr:
        for remaining in range(duration, 0, -5):
            await asyncio.sleep(5)
            report = mgr.status_report()
            logger.info(
                "active=%-20s  ticks_total=%d  cache=%s",
                report["active_source"], tick_count, report["cached_symbols"],
            )
            logger.info("feed health: %s", {
                name: info["status"] for name, info in report["feeds"].items()
            })

    logger.info("=== smoke test done — %d total ticks in %d s ===", tick_count, duration)


if __name__ == "__main__":
    asyncio.run(_smoke_test())
