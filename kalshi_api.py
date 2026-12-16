"""
kalshi_api.py — Kalshi REST API v2 async client with RSA-PSS authentication

Network stack optimisations vs. the requests-based version:
  • httpx.AsyncClient — single persistent TLS connection, HTTP keep-alive,
    connection pooling (no TCP/TLS handshake on every call)
  • HTTP/2 — request multiplexing over one socket (enabled if h2 is installed)
  • Module-level DNS cache — hostname resolved once, refreshed every 5 min,
    stale value used as fallback if re-resolution fails
  • All I/O is fully async — bot cycle never blocks the event loop
"""

import asyncio
import base64
import json
import logging
import socket
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, ValidationError

try:
    import websockets
    _WS_AVAILABLE = True
except ImportError:
    _WS_AVAILABLE = False
    logging.getLogger(__name__).warning("websockets not installed — WSS feed disabled (pip install websockets)")

import httpx
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

import config

# ─── Rate limiting ────────────────────────────────────────────────────────────
# Limit concurrent requests to Kalshi to 5 at a time (prevent 429 throttling).
# IMPORTANT: semaphore must be loop-local (not module-global) to avoid
# "Future attached to a different loop" after loop churn/restarts.

logger = logging.getLogger(__name__)

# ─── HTTP/2 availability ──────────────────────────────────────────────────────
# Install with:  pip3 install "httpx[http2]"
try:
    import h2  # noqa: F401
    _HTTP2 = True
except ImportError:
    _HTTP2 = False
    logger.debug("h2 not installed — using HTTP/1.1 (pip3 install 'httpx[http2]' for HTTP/2)")

# ─── DNS cache ────────────────────────────────────────────────────────────────
_DNS_CACHE: dict[str, tuple[str, float]] = {}  # host → (resolved_ip, expires_epoch)
_DNS_TTL = 300  # seconds between re-resolutions


def _resolve_host(host: str) -> str:
    """
    Return cached IPv4 address for *host*.
    Resolves via the OS on first call (or after TTL expiry).
    Falls back to stale cache if re-resolution fails — avoids crashing on a
    transient DNS hiccup while the TCP connection is still alive.
    """
    now = time.time()
    cached = _DNS_CACHE.get(host)
    if cached and now < cached[1]:
        return cached[0]
    try:
        # Measure resolution latency for diagnostics
        t0 = time.perf_counter()
        addrs = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
        ip = addrs[0][4][0]
        dns_ms = (time.perf_counter() - t0) * 1000
        _DNS_CACHE[host] = (ip, now + _DNS_TTL)
        logger.debug("DNS  %s → %s  (%6.1f ms / cached %ds TTL)", host, ip, dns_ms, _DNS_TTL)
        return ip
    except socket.gaierror:
        if cached:
            logger.warning("DNS re-resolution failed for %s — using stale %s", host, cached[0])
            return cached[0]
        raise

# ─── Global Socket Pinning (Professional Tier) ────────────────────────────────
# Monkeypatching getaddrinfo allows us to bypass slow OS DNS for pinned hosts
# for ALL libraries (httpx, etc) while keeping SNI and TLS headers intact.
_orig_getaddrinfo = socket.getaddrinfo

def _pinned_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    # Check if this host has been pinned in our local cache
    now = time.time()
    cached = _DNS_CACHE.get(host)
    if cached and now < cached[1]:
        # [CRITICAL RED 2 FIX] DNS Monkeypatch Protocol Mismatch: Force AF_INET
        # Divert the socket connection to the cached IPv4 instantly while guaranteeing protocol safety.
        return _orig_getaddrinfo(cached[0], port, socket.AF_INET, type, proto, flags)
    return _orig_getaddrinfo(host, port, family, type, proto, flags)

# Apply the pin globally to the process
socket.getaddrinfo = _pinned_getaddrinfo


# ─── Data models ─────────────────────────────────────────────────────────────

@dataclass
class Market:
    ticker: str
    title: str
    status: str                  # "open", "closed", "settled"
    yes_bid: int = 0             # cents (1–99)
    yes_ask: int = 0             # cents (1–99)
    volume: int = 0              # total contracts traded
    open_interest: int = 0       # outstanding contracts
    close_time: str = ""         # ISO timestamp
    category: str = ""
    subtitle: str = ""
    result: str = ""             # "yes" | "no" | "" (unsettled)
    raw: dict = field(default_factory=dict)

    @property
    def mid_price(self) -> float:
        if self.yes_bid and self.yes_ask:
            return (self.yes_bid + self.yes_ask) / 2.0
        return float(self.yes_bid or self.yes_ask)

    @property
    def spread(self) -> int:
        return self.yes_ask - self.yes_bid if self.yes_ask > self.yes_bid else 0


@dataclass
class OrderBook:
    ticker: str
    yes_bids: list[tuple[int, int]] = field(default_factory=list)  # (price, size)
    yes_asks: list[tuple[int, int]] = field(default_factory=list)

    @property
    def best_bid(self) -> int:
        return self.yes_bids[0][0] if self.yes_bids else 0

    @property
    def best_ask(self) -> int:
        return self.yes_asks[0][0] if self.yes_asks else 0


@dataclass
class OrderResult:
    order_id: str
    status: str          # "resting", "executed", "canceled"
    filled_count: int = 0
    remaining_count: int = 0
    yes_price: int = 0
    raw: dict = field(default_factory=dict)


@dataclass
class Position:
    ticker: str
    market_title: str
    position: int        # positive = YES, negative = NO
    market_result: str   # "yes" | "no" | ""
    realized_pnl: int = 0
    unrealized_pnl: int = 0
    market_exposure_cents: int = 0


class _CreateOrderRequest(BaseModel):
    """Strictly validate bot → Kalshi order placement inputs."""

    ticker: str = Field(min_length=1, max_length=64)  # e.g. KXBTCD
    action: str = Field(pattern=r"^(buy|sell)$")  # Kalshi: "buy" | "sell"
    side: str = Field(pattern=r"^(yes|no)$")  # "yes" | "no"
    count: int = Field(gt=0, le=10000)

    order_type: str = Field(pattern=r"^(limit|market)$")
    price: Optional[int] = Field(default=None, ge=0, le=99)  # cents, only for limit orders

    time_in_force: str = Field(default="gtc", pattern=r"^gtc$")
    client_order_id: str = Field(default="", max_length=64)

    model_config = ConfigDict(extra="forbid", strict=True)


# ─── WebSocket Real-Time Market Feed ────────────────────────────────────────

class MarketDataStream:
    """
    Persistent WebSocket listener for real-time Kalshi orderbook updates.
    Maintains a local price cache: {ticker: {yes_bid, yes_ask}}
    that is updated immediately on each WS message — no polling lag.
    """

    # WSS — URL from config (prod/demo api.elections.kalshi.com / demo-api.kalshi.co); override via KALSHI_WSS_URL
    WSS_URL = config.KALSHI_WSS_URL

    def __init__(self, api_key_id: str, private_key):
        self.api_key_id = api_key_id
        self._private_key = private_key
        self._price_cache: dict[str, dict] = {}   # ticker → {yes_bid, yes_ask}
        self._subscribed: set[str] = set()
        self._ws = None
        self._task: Optional[asyncio.Task] = None
        self._cmd_id = 1
        # False until _listen gives up (404/403/DNS) — then True for REST-only.
        self._ws_disabled = False
        self._logger = logging.getLogger(__name__ + ".ws")
        # Optional REST "reauth" hook to refresh auth/session context
        # before opening a new WebSocket.
        self._reauth_callback = None
        # SENTINEL-X: zero-latency ingest — sync callback only (no I/O); bot.py fills MARKET_STATE.
        self._market_state_sink: Optional[Any] = None

    def set_market_state_sink(self, sink: Optional[Any]) -> None:
        """Register callable(ticker: str, payload: dict) for live orderbook snapshots (no API calls)."""
        self._market_state_sink = sink

    def set_reauth_callback(self, callback) -> None:
        """Set an async callback invoked before WS reconnect attempts."""
        self._reauth_callback = callback

    async def _ws_ping_pong_loop(self, ws) -> None:
        """
        Explicit 30s heartbeat (ping/pong) so Kalshi knows we're still alive.

        This runs concurrently with the message receiver, so it continues
        to fire even while other coroutines are busy.
        """
        try:
            while True:
                pong_waiter = ws.ping()
                await asyncio.wait_for(pong_waiter, timeout=10)
                await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Let the outer listener handle reconnect/backoff.
            return

    def _sign_ws(self) -> dict[str, str]:
        """Generate auth headers for the WebSocket handshake."""
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        ts_ms = str(int(time.time() * 1000))
        path = urlparse(self.WSS_URL).path or "/trade-api/ws/v2"
        message = ts_ms + "GET" + path
        signature = self._private_key.sign(
            message.encode("utf-8"),
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.MAX_LENGTH,
            ),
            hashes.SHA256(),
        )
        sig_str = base64.b64encode(signature).decode("utf-8")
        return {
            "KALSHI-ACCESS-KEY":       self.api_key_id,
            "KALSHI-ACCESS-SIGNATURE": sig_str,
            "KALSHI-ACCESS-TIMESTAMP": ts_ms,
            "Kalshi-Term-Acceptance":  "true",
        }

    async def _listen(self):
        """
        WebSocket listener with silent REST fallback.

        Retries transient failures up to 3 times with exponential backoff.
        On persistent DNS errors (Errno 8) or auth failures (403/404) it logs
        ONE warning, sets _ws_disabled=True, and exits — the bot continues
        on pure REST polling with no reconnect spam in the terminal.
        """
        backoff = 1
        consecutive_failures = 0
        _MAX_FAILURES = 3
        first_failure_mono: Optional[float] = None
        hard_restart = bool(getattr(config, "WSS_NEVER_POLLING_MODE", False))
        deadline_s = float(getattr(config, "WSS_RECONNECT_DEADLINE_SECONDS", 5.0) or 5.0)

        while not self._ws_disabled:
            try:
                headers = self._sign_ws()
                async with websockets.connect(
                    self.WSS_URL,
                    additional_headers=headers,
                    ping_interval=20,
                    ping_timeout=10,
                ) as ws:
                    self._ws = ws
                    consecutive_failures = 0  # reset on successful connect
                    backoff = 1
                    first_failure_mono = None
                    self._logger.info("✅ Connected Successfully — Kalshi WSS %s", self.WSS_URL)

                    heartbeat_task = asyncio.create_task(self._ws_ping_pong_loop(ws))

                    if self._subscribed:
                        await self._send_subscribe(list(self._subscribed))

                    try:
                        async for raw in ws:
                            try:
                                msg = json.loads(raw)
                                self._handle_message(msg)
                            except Exception as exc:
                                self._logger.debug("WSS parse error: %s", exc)
                    finally:
                        try:
                            heartbeat_task.cancel()
                            await heartbeat_task
                        except Exception:
                            pass

            except OSError as exc:
                # Errno 8 = nodename nor servname provided (DNS failure)
                self._ws = None
                consecutive_failures += 1
                if first_failure_mono is None:
                    first_failure_mono = time.monotonic()
                if hard_restart and (time.monotonic() - first_failure_mono) >= deadline_s:
                    self._logger.error(
                        "WSS reconnect failed for %.1fs (DNS error: %s) — NEVER-POLLING mode: exiting for PM2 restart.",
                        time.monotonic() - first_failure_mono,
                        exc,
                    )
                    os._exit(1)
                if consecutive_failures >= _MAX_FAILURES:
                    self._ws_disabled = True
                    self._logger.warning(
                        "WSS disabled after %d DNS failures (%s) — falling back to REST polling.",
                        _MAX_FAILURES, exc,
                    )
                    return
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

            except Exception as exc:
                self._ws = None
                consecutive_failures += 1
                if first_failure_mono is None:
                    first_failure_mono = time.monotonic()

                # Hard-stop on 404 / 403 — URL or auth is wrong, no point retrying
                err_str = str(exc)
                is_hard_fail = (
                    "404" in err_str or "403" in err_str
                    or "InvalidStatusCode" in type(exc).__name__
                    and getattr(exc, "status_code", 0) in (403, 404)
                )
                if hard_restart and (is_hard_fail or (time.monotonic() - first_failure_mono) >= deadline_s):
                    self._logger.error(
                        "WSS reconnect failed for %.1fs (%s) — NEVER-POLLING mode: exiting for PM2 restart.",
                        time.monotonic() - first_failure_mono,
                        exc,
                    )
                    os._exit(1)
                if is_hard_fail or consecutive_failures >= _MAX_FAILURES:
                    self._ws_disabled = True
                    self._logger.warning(
                        "WSS disabled (%s) — falling back to REST polling. "
                        "Check WSS_URL or Kalshi API key permissions.",
                        exc,
                    )
                    return

                self._logger.debug("WSS transient error (%s) — retry in %ds", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    def _handle_message(self, msg: dict):
        """Parse a Kalshi orderbook_snapshot or orderbook_delta message."""
        msg_type = msg.get("type", "")
        data = msg.get("msg", {})
        ticker = data.get("market_ticker") or data.get("ticker", "")
        if not ticker:
            return

        if msg_type in ("orderbook_snapshot", "orderbook_delta"):
            yes_bids = data.get("yes", []) or []
            yes_asks = data.get("no", []) or []  # Kalshi: 'no' side = yes ask
            bid = yes_bids[0][0] if yes_bids else None
            ask = yes_asks[0][0] if yes_asks else None
            entry = self._price_cache.setdefault(ticker, {})
            if bid is not None:
                entry["yes_bid"] = bid
            if ask is not None:
                entry["yes_ask"] = ask
            # Depth (top levels only) for SENTINEL-X MARKET_STATE — keep handler O(1) / no awaits
            entry["yes_levels"] = yes_bids[:20]
            entry["no_levels"] = yes_asks[:20]
            if bid is not None and ask is not None:
                entry["mid_yes"] = (float(bid) + float(ask)) / 2.0
            elif bid is not None:
                entry["mid_yes"] = float(bid)
            elif ask is not None:
                entry["mid_yes"] = float(ask)
            else:
                entry.pop("mid_yes", None)
            self._logger.debug("[WS] %s  bid=%s ask=%s", ticker, bid, ask)
            sink = getattr(self, "_market_state_sink", None)
            if sink is not None:
                try:
                    sink(
                        ticker,
                        {
                            "yes_bid": bid,
                            "yes_ask": ask,
                            "mid_yes": entry.get("mid_yes"),
                            "yes_levels": entry.get("yes_levels", []),
                            "no_levels": entry.get("no_levels", []),
                            "ts": time.time(),
                        },
                    )
                except Exception:
                    pass

    async def _send_subscribe(self, tickers: list[str]):
        """Send a subscription command for a list of tickers."""
        if not self._ws:
            return
        cmd = {
            "id": self._cmd_id,
            "cmd": "subscribe",
            "params": {
                "channels": ["orderbook_delta"],
                "market_tickers": tickers,
            },
        }
        self._cmd_id += 1
        try:
            await self._ws.send(json.dumps(cmd))
            self._logger.debug("[WS] Subscribed to %d tickers", len(tickers))
        except Exception as exc:
            self._logger.warning("[WS] Subscribe failed: %s", exc)

    async def subscribe(self, tickers: list[str]):
        """Subscribe to orderbook updates for the given tickers.
        No-ops silently if the WS feed has been disabled (REST fallback mode)."""
        if self._ws_disabled:
            return
        new = [t for t in tickers if t not in self._subscribed]
        if not new:
            return
        self._subscribed.update(new)
        await self._send_subscribe(new)

    def get_price(self, ticker: str) -> Optional[dict]:
        """Return {yes_bid, yes_ask} from cache, or None if not yet received."""
        return self._price_cache.get(ticker)

    def start(self):
        """Launch the listener task if websockets is available."""
        if not _WS_AVAILABLE:
            self._logger.warning("websockets library missing — WSS feed disabled")
            return
        self._task = asyncio.ensure_future(self._listen())

    async def stop(self):
        """Gracefully cancel the listener task."""
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._ws:
            await self._ws.close()

    async def reconnect(self, timeout_seconds: float = 15.0) -> bool:
        """
        Force a WebSocket reconnect attempt (used for Ghost Recovery softening).
        """
        if not _WS_AVAILABLE:
            return False

        # Task 2: before opening a new WebSocket, force REST re-auth
        # (fresh signed requests / updated session context).
        reauth_cb = getattr(self, "_reauth_callback", None)
        if reauth_cb is not None:
            try:
                await reauth_cb()
            except Exception as exc:
                self._logger.warning("[RECOVERY] WSS re-auth failed; aborting reconnect: %s", str(exc)[:120])
                return False

        # Allow reconnect attempts even if the listener previously fell back.
        self._ws_disabled = False

        # Best-effort cleanup of any old connection/task.
        try:
            if self._task and not self._task.done():
                self._task.cancel()
        except Exception:
            pass

        try:
            if self._ws:
                await self._ws.close()
        except Exception:
            pass

        self._ws = None
        self._task = asyncio.ensure_future(self._listen())

        deadline = time.monotonic() + float(timeout_seconds)
        while time.monotonic() < deadline:
            ws = self._ws
            if ws is not None and not getattr(ws, "closed", False):
                return True
            await asyncio.sleep(0.5)

        return False


# ─── Client ───────────────────────────────────────────────────────────────────

class KalshiClient:
    """
    Async wrapper around Kalshi REST API v2.

    One instance per bot process — the shared httpx.AsyncClient keeps a pool
    of TLS connections alive so each API call skips the TCP + TLS handshake.
    """

    def __init__(
        self,
        api_key_id: str = config.KALSHI_API_KEY_ID,
        private_key_path: str = config.KALSHI_PRIVATE_KEY_PATH,
        base_url: str = config.KALSHI_BASE_URL,
    ):
        self.api_key_id = api_key_id
        self.base_url = base_url.rstrip("/")
        # Multi-host failover pool
        self._api_hosts = [
            "api.elections.kalshi.com",
            "trading-api.kalshi.com",
            "api.kalshi.com",
        ]
        # Move the chosen base_url host to the front of the line
        host_to_find = base_url.replace("https://", "").split("/")[0]
        if host_to_find in self._api_hosts:
            self._api_hosts.remove(host_to_find)
            self._api_hosts.insert(0, host_to_find)
        self._current_host_idx = 0

        # ── Network Stack Optimization (Professional Tier) ────────────────────
        # We pre-resolve the host once to prime our global socket pin.
        # This bypasses DNS lag for all future requests without breaking TLS/SNI.
        api_ip = _resolve_host(self._api_hosts[0]) if self._api_hosts[0] else None
        if api_ip:
            logger.debug("Network stack: Global Socket Pin Active [%s -> %s]", self._api_hosts[0], api_ip)

        # Session is created lazily inside the active running loop.
        self._session: Optional[httpx.AsyncClient] = None
        self._session_loop_id: Optional[int] = None
        self._session_lock: Optional[asyncio.Lock] = None
        self._request_semaphore: Optional[asyncio.Semaphore] = None
        self._request_semaphore_loop_id: Optional[int] = None

        self._private_key = self._load_private_key(private_key_path)
        proto = "HTTP/2" if _HTTP2 else "HTTP/1.1"
        logger.info("KalshiClient initialised → %s  [%s, keep-alive]", base_url, proto)

        # ── WebSocket real-time feed ──────────────────────────────────────────
        self.stream = MarketDataStream(self.api_key_id, self._private_key)
        # Task 2: let WS reconnect force a REST re-auth (fresh signed call)
        # before attempting to open a new socket.
        try:
            self.stream.set_reauth_callback(self.get_balance)
        except Exception:
            pass

    def start_stream(self):
        """Start the background WSS listener. Call once after the event loop is running."""
        self.stream.start()
        logger.info("MarketDataStream started — real-time orderbook feed active")

    def get_cached_price(self, ticker: str) -> Optional[dict]:
        """
        Return {yes_bid, yes_ask} from the WSS cache for *ticker*.
        Falls back to None if no WS data has arrived yet for this ticker.
        """
        return self.stream.get_price(ticker)

    async def close(self):
        """Cleanly drain the connection pool and stop the WSS feed."""
        await self.stream.stop()
        if self._session is not None:
            await self._session.aclose()
            self._session = None
            self._session_loop_id = None

    async def _ensure_session(self) -> httpx.AsyncClient:
        """
        Ensure httpx.AsyncClient is bound to the current running loop.
        Recreate if loop changed to avoid "Future attached to a different loop".
        """
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        if self._session_lock is None:
            self._session_lock = asyncio.Lock()
        async with self._session_lock:
            if self._session is not None and self._session_loop_id == loop_id:
                return self._session
            if self._session is not None:
                try:
                    await self._session.aclose()
                except Exception:
                    pass
            self._session = httpx.AsyncClient(
                base_url=self.base_url,
                trust_env=False,  # v4.9: Kalshi API always direct — no HTTP_PROXY tunnel to localhost
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Connection": "keep-alive",
                },
                limits=httpx.Limits(
                    max_keepalive_connections=20,
                    max_connections=50,
                    keepalive_expiry=60.0,
                ),
                timeout=httpx.Timeout(5.0, connect=2.0),
                http2=_HTTP2,
            )
            self._session_loop_id = loop_id
            return self._session

    def _ensure_request_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        if self._request_semaphore is None or self._request_semaphore_loop_id != loop_id:
            self._request_semaphore = asyncio.Semaphore(5)
            self._request_semaphore_loop_id = loop_id
        return self._request_semaphore

    # ── Authentication ────────────────────────────────────────────────────────

    @staticmethod
    def _load_private_key(path: str):
        key_path = Path(path)
        if not key_path.exists():
            raise FileNotFoundError(
                f"RSA private key not found at '{path}'. "
                "Generate with: openssl genrsa -out kalshi_private_key.pem 2048"
            )
        with open(key_path, "rb") as fh:
            return serialization.load_pem_private_key(
                fh.read(), password=None, backend=default_backend()
            )

    _API_PREFIX = "/trade-api/v2"

    def _sign_request(self, method: str, path: str) -> dict[str, str]:
        ts_ms = str(int(time.time() * 1000))
        clean_path = self._API_PREFIX + path.split("?")[0]
        message = ts_ms + method.upper() + clean_path
        signature = self._private_key.sign(
            message.encode("utf-8"),
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.MAX_LENGTH,
            ),
            hashes.SHA256(),
        )
        return {
            "KALSHI-ACCESS-KEY":       self.api_key_id,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode("utf-8"),
            "KALSHI-ACCESS-TIMESTAMP": ts_ms,
        }

    async def _request(
        self,
        method: str,
        path: str,
        params: Optional[dict] = None,
        json_body: Optional[dict] = None,
        retries: int = 3,
        return_empty_on_4xx: bool = False,
    ) -> dict[str, Any]:
        """Execute a signed async HTTP request with automatic retry on 5xx / 429."""
        auth_headers = self._sign_request(method, path)
        session = await self._ensure_session()
        req_sem = self._ensure_request_semaphore()

        for attempt in range(1, retries + 1):
            try:
                # Acquire semaphore before request — max 5 concurrent requests to Kalshi
                async with req_sem:
                    # DNS Failover loop: try current host, switch on connection error
                    host = self._api_hosts[self._current_host_idx]
                    full_url = f"https://{host}{self._API_PREFIX}{path}"
                    
                    try:
                        resp = await session.request(
                            method,
                            full_url,
                            params=params,
                            json=json_body,
                            headers=auth_headers,
                        )
                    except (httpx.ConnectError, httpx.ConnectTimeout) as dns_err:
                        # Fast failover if DNS/Connect fails
                        self._current_host_idx = (self._current_host_idx + 1) % len(self._api_hosts)
                        new_host = self._api_hosts[self._current_host_idx]
                        logger.warning("DNS/Connect failed on %s. Switching to %s (%s)", host, new_host, dns_err)
                        full_url = f"https://{new_host}{self._API_PREFIX}{path}"
                        resp = await session.request(
                            method,
                            full_url,
                            params=params,
                            json=json_body,
                            headers=auth_headers,
                        )
                    if resp.status_code == 429:
                        wait = 2 ** attempt
                        logger.warning("Rate-limited (429). Waiting %ds…", wait)
                        await asyncio.sleep(wait)
                        auth_headers = self._sign_request(method, path)  # fresh timestamp
                        continue
                    if resp.status_code >= 500:
                        logger.warning("Server error %d (attempt %d/%d)", resp.status_code, attempt, retries)
                        await asyncio.sleep(2 ** attempt)
                        auth_headers = self._sign_request(method, path)
                        continue
                    if 400 <= resp.status_code < 500:
                        if return_empty_on_4xx:
                            return {}
                        try:
                            err_msg = resp.json()
                        except Exception:
                            err_msg = resp.text
                        logger.error("  [API ERR] %d %s: %s", resp.status_code, resp.reason_phrase, err_msg)
                    
                    resp.raise_for_status()
                    return resp.json()
            except httpx.RequestError as exc:
                if attempt == retries:
                    logger.error("Request failed after %d attempts: %s", retries, exc)
                    raise
                logger.warning("Request error (attempt %d/%d): %s", attempt, retries, exc)
                await asyncio.sleep(2 ** attempt)

        return {}

    # ── Market endpoints ──────────────────────────────────────────────────────

    async def get_events(
        self,
        limit: int = 100,
        status: str = "open",
        cursor: str = "",
    ) -> tuple[list[dict], str]:
        """Fetch open prediction market events. Returns (events_list, next_cursor)."""
        params: dict[str, Any] = {"limit": limit, "status": status}
        if cursor:
            params["cursor"] = cursor
        data = await self._request("GET", "/events", params=params)
        return data.get("events", []), data.get("cursor", "")

    async def get_event_markets(self, event_ticker: str) -> list[Market]:
        """Fetch all markets belonging to a specific event (single page). For full expansion use get_event_markets_all."""
        data = await self._request("GET", "/markets", params={"event_ticker": event_ticker})
        return [self._parse_market(m) for m in data.get("markets", [])]

    async def get_event_markets_all(self, event_ticker: str, limit_per_page: int = 200) -> list[Market]:
        """Fetch all sub-markets (strikes) for an event by paginating until no more cursor. Use for Hourly Range etc."""
        all_markets: list[Market] = []
        cursor = ""
        while True:
            batch, cursor = await self.get_markets(
                limit=limit_per_page, status="open", event_ticker=event_ticker, cursor=cursor
            )
            all_markets.extend(batch)
            if not cursor or not batch:
                break
        return all_markets

    async def get_markets(
        self,
        limit: int = 1000,
        cursor: str = "",
        status: str = "open",
        event_ticker: str = "",
        min_close_ts: Optional[int] = None,
        max_close_ts: Optional[int] = None,
        category: str = "",
        series_ticker: str = "",
    ) -> tuple[list[Market], str]:
        """
        GET /markets. Prefer ``series_ticker`` (Kalshi-supported) over ``category`` —
        category may be ignored server-side; ``series_ticker`` filters by series.
        """
        params: dict[str, Any] = {"limit": limit, "status": status}
        if cursor:         params["cursor"] = cursor
        if event_ticker:   params["event_ticker"] = event_ticker
        if min_close_ts:   params["min_close_ts"] = min_close_ts
        if max_close_ts:   params["max_close_ts"] = max_close_ts
        if category:       params["category"] = category
        if series_ticker:  params["series_ticker"] = series_ticker

        data = await self._request("GET", "/markets", params=params)
        markets = [self._parse_market(m) for m in data.get("markets", [])]
        return markets, data.get("cursor", "")

    async def get_market(self, ticker: str) -> Market:
        data = await self._request("GET", f"/markets/{ticker}")
        return self._parse_market(data.get("market", data))

    # Common index / milestone IDs to try when primary RTI endpoint returns 404
    _RTI_FALLBACK_MILESTONE_IDS: dict[str, list[str]] = {
        "eth": ["ETHUSD", "ETH", "KXETH", "KXETHD", "ethereum", "ETH-USD"],
        "btc": ["BTCUSD", "BTC", "KXBTC", "KXBTCD", "bitcoin", "BTC-USD"],
    }

    async def get_live_data(self, data_type: str, milestone_id: str) -> Optional[dict]:
        """
        Fetch real-time index (RTI) / live data for a milestone.
        On 404, tries common fallback milestone IDs for the asset. Returns details dict or None.
        """
        candidates = [milestone_id]
        fallbacks = self._RTI_FALLBACK_MILESTONE_IDS.get(data_type.lower(), [])
        for fb in fallbacks:
            if fb != milestone_id and fb not in candidates:
                candidates.append(fb)

        for mid in candidates:
            try:
                data = await self._request(
                    "GET", f"/live_data/{data_type}/milestone/{mid}",
                    return_empty_on_4xx=True,
                )
                if not data:
                    continue
                out = data.get("live_data", {}).get("details", data.get("live_data", {}))
                if out:
                    return out
            except Exception:
                continue
        return None

    async def get_orderbook(self, ticker: str, depth: int = 5) -> OrderBook:
        depth_i = int(depth)
        depth_i = max(1, min(depth_i, 20))
        ticker_s = str(ticker).strip()
        # Avoid pathological tickers causing log/URI issues.
        if not ticker_s or len(ticker_s) > 64:
            ticker_s = str(ticker)[:64]

        data = await self._request("GET", f"/markets/{ticker_s}/orderbook", params={"depth": depth_i})
        ob_data = data.get("orderbook", {})
        yes_bids_raw = ob_data.get("yes", [])
        yes_asks_raw = ob_data.get("no", [])
        yes_bids: list[tuple[int, int]] = []
        for entry in yes_bids_raw if isinstance(yes_bids_raw, list) else []:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            try:
                p = int(entry[0])
                q = int(entry[1])
            except Exception:
                continue
            if 0 <= p <= 99 and q >= 0:
                yes_bids.append((p, q))

        yes_asks: list[tuple[int, int]] = []
        for entry in yes_asks_raw if isinstance(yes_asks_raw, list) else []:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            try:
                p_no = int(entry[0])
                q = int(entry[1])
            except Exception:
                continue
            # Kalshi "no" side gives YES price as (100 - no_price)
            yes_p = 100 - p_no
            if 0 <= yes_p <= 99 and q >= 0:
                yes_asks.append((yes_p, q))

        return OrderBook(ticker=ticker_s, yes_bids=yes_bids, yes_asks=yes_asks)

    @staticmethod
    def _parse_market(m: dict) -> Market:
        def _clean_str(v: Any, max_len: int) -> str:
            if v is None:
                return ""
            if not isinstance(v, str):
                v = str(v)
            v = v.replace("\r", " ").replace("\n", " ").strip()
            return v[:max_len]

        def _cents(key_int, key_dollars, fallback=0):
            v = m.get(key_int)
            if v is not None and v != 0:
                return int(v)
            v = m.get(key_dollars)
            if v is not None and v != 0:
                return max(1, min(99, round(float(v) * 100)))
            return fallback

        yes_bid = _cents("yes_bid", "yes_bid_dollars")
        yes_ask = _cents("yes_ask", "yes_ask_dollars")

        if not yes_bid and not yes_ask:
            lp = _cents("last_price", "last_price_dollars", 50)
            yes_bid = max(lp - 1, 1)
            yes_ask = min(lp + 1, 99)

        volume = int(float(
            m.get("volume") or m.get("volume_fp") or m.get("volume_24h_fp") or 0
        ))
        open_interest = int(float(
            m.get("open_interest") or m.get("open_interest_fp") or 0
        ))

        return Market(
            ticker=_clean_str(m.get("ticker", ""), 48),
            title=_clean_str(m.get("title", m.get("subtitle", "")), 140),
            subtitle=_clean_str(m.get("subtitle", ""), 140),
            status=_clean_str(m.get("status", ""), 20),
            yes_bid=yes_bid,
            yes_ask=yes_ask,
            volume=volume,
            open_interest=open_interest,
            close_time=_clean_str(m.get("close_time", m.get("expiration_time", "")), 60),
            category=_clean_str(m.get("category", m.get("market_type", "")), 60),
            result=_clean_str(m.get("result", ""), 10),
            raw=m,
        )

    # ── Portfolio endpoints ───────────────────────────────────────────────────

    async def get_balance(self) -> int:
        """Return available cash balance in cents."""
        data = await self._request("GET", "/portfolio/balance")
        return data.get("balance", 0) or 0

    async def get_positions(self) -> list[Position]:
        """Return list of current open positions."""
        data = await self._request("GET", "/portfolio/positions")
        positions = []
        for p in data.get("market_positions", []):
            pos_count = p.get("position", 0)
            positions.append(Position(
                ticker=p.get("ticker", ""),
                market_title=p.get("market_title", ""),
                position=pos_count,
                market_result=p.get("market_result", ""),
                realized_pnl=p.get("realized_pnl", 0),
                unrealized_pnl=p.get("unrealized_pnl", 0),
                market_exposure_cents=abs(pos_count) * 50,
            ))
        return positions

    async def get_fills(self, limit: int = 100) -> list[dict]:
        """Return recent order fills."""
        data = await self._request("GET", "/portfolio/fills", params={"limit": limit})
        return data.get("fills", [])

    # ── Order endpoints ───────────────────────────────────────────────────────

    async def create_order(
        self,
        ticker: str,
        action: str,
        side: str,
        count: int,
        order_type: str = "limit",
        price: Optional[int] = None,
        time_in_force: str = "gtc",
        client_order_id: str = "",
    ) -> OrderResult:
        """Place a limit or market order."""
        # Strict input validation to reduce attack surface (e.g. malicious
        # Kalshi/LLM responses causing malformed order payloads).
        try:
            req = _CreateOrderRequest(
                ticker=ticker,
                action=str(action).lower(),
                side=str(side).lower(),
                count=count,
                order_type=str(order_type).lower(),
                price=price if price is None else int(price),
                time_in_force=str(time_in_force).lower(),
                client_order_id=str(client_order_id or ""),
            )
        except ValidationError as e:
            raise ValueError(f"Invalid create_order request: {e}") from e

        if req.order_type == "limit" and req.price is None:
            raise ValueError("Invalid create_order request: limit orders require price")
        if req.order_type == "market" and req.price is not None:
            raise ValueError("Invalid create_order request: market orders must use price=None")

        # [KALSHI V2 COMPLIANCE] All limit orders MUST use "yes_price" regardless of side.
        side_norm = req.side

        body: dict[str, Any] = {
            "ticker": req.ticker,
            "action": req.action,
            "side": side_norm,
            "count": int(req.count),
            "type": req.order_type,
            "client_order_id": str(req.client_order_id or uuid.uuid4()),
        }

        if req.price is not None:
            # Kalshi V2 STRICT limit order pricing rules
            # The 'price' argument from the bot represents the target cost in cents (e.g., 85).
            p_int = int(req.price)
            if side_norm == "no":
                # To buy 'no' for 85c, you MUST send yes_price = 15.
                body["yes_price"] = 100 - p_int 
            else:
                body["yes_price"] = p_int

        logger.info("  [API REQ] POST /portfolio/orders Payload: %s", body)

        data = await self._request("POST", "/portfolio/orders", json_body=body)
        order_data = data.get("order", data)
        return OrderResult(
            order_id=order_data.get("order_id", ""),
            status=order_data.get("status", ""),
            filled_count=order_data.get("filled_count", 0),
            remaining_count=order_data.get("remaining_count", 0),
            yes_price=order_data.get("yes_price", price or 0),
            raw=order_data,
        )

    async def cancel_order(self, order_id: str) -> dict:
        oid = str(order_id).strip()
        if not oid or len(oid) > 64:
            raise ValueError("Invalid cancel_order order_id")
        # Prevent path injection by restricting allowed characters.
        if not all(c.isalnum() or c in ("-", "_") for c in oid):
            raise ValueError("Invalid cancel_order order_id characters")
        return await self._request("DELETE", f"/portfolio/orders/{oid}")

    async def cancel_all_orders(self):
        """Emergency: cancel all currently resting orders."""
        orders = await self.get_orders()
        if not orders:
            return
        
        logger.info("Emergency: Canceling %d open orders...", len(orders))
        tasks = []
        for o in orders:
            oid = o.get("order_id")
            if oid:
                tasks.append(self.cancel_order(oid))
        
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def get_orders(self, ticker: Optional[str] = None, limit: int = 100) -> list[dict]:
        params: dict[str, Any] = {"limit": limit}
        if ticker:
            params["ticker"] = ticker
        data = await self._request("GET", "/portfolio/orders", params=params)
        return data.get("orders", [])

    async def get_fill_price_for_order(self, order_id: str, ticker: Optional[str] = None) -> Optional[int]:
        """
        Return the fill price (cents) for a given order_id by matching recent fills.
        Used for slippage tracking: expected_price vs actual_fill_price.
        """
        fills = await self.get_fills(limit=30)
        for f in fills:
            if f.get("order_id") == order_id:
                # Kalshi may return yes_price or price in fill
                price = f.get("yes_price") or f.get("price")
                if price is not None:
                    return int(price)
                return None
        return None


# ─── Smoke test ───────────────────────────────────────────────────────────────

async def _smoke_test():
    client = KalshiClient()
    try:
        print("\n🚀 Starting Professional Tier Latency Benchmark...")
        latencies = []
        for i in range(5):
            t0 = time.perf_counter()
            await client.get_balance()
            dt = (time.perf_counter() - t0) * 1000
            latencies.append(dt)
            print(f"  Sample {i+1}: {dt:>5.1f} ms")
        
        avg = sum(latencies) / len(latencies)
        print(f"\n📊 Performance Summary:")
        print(f"  Average RTT: {avg:.1f} ms")
        print(f"  Status: {'✅ Professional Tier' if avg < 40 else '⚠️ Optimization Needed'}")
        
    finally:
        await client.close()

if __name__ == "__main__":
    import logging as _logging
    _logging.basicConfig(level=logging.DEBUG)
    asyncio.run(_smoke_test())
