"""
agents.py — Five AI trading agents powered by LLMs.
Each agent independently evaluates a Kalshi market and returns a probability score (0.0–1.0).

v4.9.0-MASTER-AUTO (Cloud-Pure): OpenRouter Trinity primary + Gemini API siphon fallback —
direct HTTPS egress (trust_env=False on httpx; no local LLM / tunnel / localhost inference).
Stable stack: gemini-1.5-flash-8b, meta-llama/llama-3.1-8b-instruct, deepseek/deepseek-chat.
"""

import asyncio
import contextvars
import json
import logging
import math
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from typing import Optional, Any
from pydantic import BaseModel, ConfigDict, Field, ValidationError

import anthropic
import httpx
from google import genai
from google.genai import types as genai_types

import config
import prompts
from kalshi_api import Market, OrderBook

# Optional daily spend cap (wired from bot.py via set_spend_tracker)
_spend_tracker: Optional[Any] = None


def set_spend_tracker(tracker: Any) -> None:
    """Register DailyBudgetMonitor from bot startup."""
    global _spend_tracker
    _spend_tracker = tracker


def _record_gemini_usage(model: str, response: Any) -> None:
    """Best-effort token accounting for budget sentry."""
    global _spend_tracker
    if _spend_tracker is None:
        return
    um = getattr(response, "usage_metadata", None)
    rates = getattr(config, "GEMINI_SPEND_RATES_USD_PER_MTOK", {})
    fb = float(getattr(config, "AI_SPEND_FALLBACK_USD_PER_CALL", 0.00015))
    if um is None:
        _spend_tracker.add_usd(fb)
        return
    inp = int(getattr(um, "prompt_token_count", None) or 0)
    out = int(getattr(um, "candidates_token_count", None) or 0)
    if inp == 0 and out == 0:
        _spend_tracker.add_usd(fb)
        return
    _spend_tracker.record_gemini_usage(model, inp, out, rates, fb)

# ─── Auto-Switch Failover state (Gemini 429/Quota → DeepSeek for 4h) ─────────
_gemini_failover_until: float = 0.0       # time.monotonic() until which we use backup
_last_health_check_mono: float = 0.0     # last check_primary_health() call
_backup_spend_cents_today: float = 0.0
_backup_spend_date_utc: str = ""          # "YYYY-MM-DD" for daily reset
_brain_use_deepseek: bool = False         # set True during Phase 1 when failover + edge>15% + budget
HEALTH_CHECK_INTERVAL_SECONDS: float = 3600.0  # test Gemini at most once per hour
OPENROUTER_URL: str = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"
EDEN_AI_CHAT_URL: str = "https://api.edenai.run/v3/llm/chat/completions"

# Outbound AI SDKs: ignore HTTP_PROXY/HTTPS_PROXY so traffic is not tunneled to a dev machine.
_shared_ai_httpx: Optional[httpx.AsyncClient] = None


def _shared_ai_httpx_client() -> httpx.AsyncClient:
    global _shared_ai_httpx
    if _shared_ai_httpx is None:
        _shared_ai_httpx = httpx.AsyncClient(
            trust_env=False,
            timeout=httpx.Timeout(
                float(config.HTTP_TIMEOUT_SECONDS),
                connect=float(config.HTTP_CONNECT_TIMEOUT_SECONDS),
            ),
        )
    return _shared_ai_httpx
ALTCOIN_PREFIXES: tuple[str, ...] = ("KXETH", "KXSOL", "KXXRP")
# Emergency Brain Failover: openrouter/auto picks best available free model (e.g. Llama 3.3 70B)
OPENROUTER_AUTO_MODEL: str = "openrouter/auto"
# DeepSeek V3.2 ~$0.26/M in, $0.38/M out; estimate 2¢ per Brain agent call (conservative)
BACKUP_ESTIMATE_CENTS_PER_CALL: float = 2.0

# Cooldown: after Gemini 429/503 we use OpenRouter for this many seconds, then try Gemini again
BRAIN_OPENROUTER_COOLDOWN_SECONDS: float = 30.0
_brain_openrouter_failover_until: float = 0.0  # time.monotonic() until which we use OpenRouter for Brain
_openrouter_last_success: float = 0.0
_openrouter_last_error: Optional[str] = None

# Resilience counters for Daily P&L Dashboard (reset only on process restart)
_eye_failover_count: int = 0   # backup Eye chain (sniper / Groq / SiliconFlow)
_brain_failover_count: int = 0  # Gemini -> OpenRouter


def _is_gemini_brain_exhausted(exc: BaseException) -> bool:
    """True if exception indicates 429 (Quota) or 503 (Overloaded) — triggers OpenRouter free fallback."""
    s = (str(exc) or "").upper()
    if "429" in s or "503" in s or "OVERLOADED" in s or "RESOURCE_EXHAUSTED" in s or "QUOTA" in s or "RATE_LIMIT" in s:
        return True
    code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    return code in (429, 503)


# Optional: Groq for Primary Scanner ("The Eyes") — math-only edge check
try:
    from groq import Groq, RateLimitError as GroqRateLimitError
    _GROQ_AVAILABLE = True
except ImportError:
    _GROQ_AVAILABLE = False
    Groq = None  # type: ignore
    GroqRateLimitError = None  # type: ignore

# Optional: OpenAI (used with base_url for OpenRouter Brain failover)
try:
    from openai import AsyncOpenAI, APIStatusError
    _OPENAI_AVAILABLE = True
except ImportError:
    APIStatusError = ()  # type: ignore[misc, assignment]
    _OPENAI_AVAILABLE = False
    AsyncOpenAI = None  # type: ignore

logger = logging.getLogger(__name__)

_brain_inference_source_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "brain_inference_source",
    default="GEMINI_CLOUD",
)
# OpenRouter Trinity Brain model for this consensus evaluation (set before parallel agents).
_brain_trinity_model_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "brain_trinity_model",
    default="",
)


class OpenRouterSiphonError(Exception):
    """OpenRouter returned 402/429/5xx — caller should alert and siphon Gemini."""


def _openrouter_triggers_siphon(exc: BaseException) -> bool:
    """True for payment/rate-limit/server errors that should trigger Gemini siphon + Discord."""
    sc = getattr(exc, "status_code", None)
    if sc is not None:
        try:
            code = int(sc)
            if code in (402, 429) or (500 <= code < 600):
                return True
        except (TypeError, ValueError):
            pass
    s = (str(exc) or "").lower()
    if "402" in s or "429" in s or "payment" in s or "insufficient" in s:
        return True
    for frag in ("500", "501", "502", "503", "504", "520", "522", "524", "internal server"):
        if frag in s:
            return True
    return False


_last_siphon_alert_mono: float = 0.0
SIPHON_ALERT_COOLDOWN_SEC: float = 120.0


def _schedule_openrouter_siphon_alert() -> None:
    """Discord: one alert per cooldown when siphoning to Gemini."""
    global _last_siphon_alert_mono
    if _alert_fn is None:
        return
    now = time.monotonic()
    if now - _last_siphon_alert_mono < SIPHON_ALERT_COOLDOWN_SEC:
        return
    _last_siphon_alert_mono = now
    msg = "⚠️ OpenRouter error/limit. Siphoning Gemini credits for recovery."
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_alert_fn(msg))
    except RuntimeError:
        logger.warning("[OR] siphon alert skipped (no asyncio loop): %s", msg)


def select_openrouter_brain_model(edge: Optional[float]) -> str:
    """Sniper for edge in [12%,20%); Quant for edge >= 20%."""
    e = float(edge or 0.0)
    qmin = float(config.OR_QUANT_EDGE_MIN)
    smin = float(config.OR_SNIPER_EDGE_MIN)
    if e >= qmin:
        return getattr(config, "OPENROUTER_OR_QUANT", "deepseek/deepseek-chat")
    if e >= smin:
        return getattr(config, "OPENROUTER_OR_SNIPER", "meta-llama/llama-3.1-8b-instruct")
    return getattr(config, "OPENROUTER_OR_SNIPER", "meta-llama/llama-3.1-8b-instruct")


def _record_openrouter_from_completion(model: str, response: Any) -> None:
    """Charge OpenRouter bucket from chat.completion usage (or fallback)."""
    global _spend_tracker
    if _spend_tracker is None:
        return
    fb = float(getattr(config, "OPENROUTER_SPEND_FALLBACK_USD_PER_CALL", 0.00025))
    usage = getattr(response, "usage", None)
    pt, ct = 0, 0
    if usage is not None:
        pt = int(getattr(usage, "prompt_tokens", None) or 0)
        ct = int(getattr(usage, "completion_tokens", None) or 0)
        if hasattr(usage, "model_dump"):
            try:
                d = usage.model_dump()
                pt = int(d.get("prompt_tokens") or pt)
                ct = int(d.get("completion_tokens") or ct)
            except Exception:
                pass
    rates = getattr(config, "OPENROUTER_SPEND_RATES_USD_PER_MTOK", {})
    if pt == 0 and ct == 0:
        _spend_tracker.add_openrouter_usd(fb)
        return
    m = (model or "").lower()
    keys = [k for k in rates if k != "__default__"]
    keys.sort(key=len, reverse=True)
    key = "__default__"
    for k in keys:
        if k in m:
            key = k
            break
    _def = (
        config.OPENROUTER_SPEND_DEFAULT_IN_USD_PER_MTOK,
        config.OPENROUTER_SPEND_DEFAULT_OUT_USD_PER_MTOK,
    )
    rin, rout = rates.get(key, rates.get("__default__", _def))
    usd = (pt / 1_000_000.0) * rin + (ct / 1_000_000.0) * rout
    _spend_tracker.add_openrouter_usd(max(usd, fb * 0.25))


def _openrouter_completion_extra_body() -> dict[str, Any]:
    """OpenRouter extra_body: site attribution only (http_referer, X-Title).

    Do not add ``provider`` / ``cache`` here — OpenRouter returns 400 Unrecognized key "cache"
    for the former Anthropic-style prompt-cache hint.
    """
    return {
        "http_referer": getattr(config, "OPENROUTER_HTTP_REFERER", "") or "https://kalshi.com",
        "X-Title": getattr(config, "OPENROUTER_APP_TITLE", "KalshiBot"),
    }


class _BrainDecisionOutput(BaseModel):
    """
    Strict schema for compact Brain JSON payloads: {conviction_score, logic}.

    Hardening goals:
    - Reject extra keys (prevents prompt/schema confusion).
    - Enforce types and bounds.
    - Keep `logic` short and sanitized (no control chars).
    """

    conviction_score: float = Field(ge=0.0, le=1.0)
    logic: str = Field(min_length=0, max_length=240)

    model_config = ConfigDict(extra="forbid", strict=True)


# ─── Real-time crypto price resolution ───────────────────────────────────────
#
# Priority order:
#   1. PriceFeedManager (price_feed.py) — live Binance WS / CryptoCompare WS / CoinGecko REST
#      Available only when the bot has started the feed manager (see bot.py).
#   2. _CryptoPriceCache — lightweight CoinGecko REST fallback used when the
#      feed manager is not running (e.g. unit tests, standalone agent calls).
#
# Agents call  get_crypto_price(symbol)  — the routing is transparent.

class _CryptoPriceCache:
    """
    Lightweight CoinGecko REST fallback.  TTL=90 s, no API key, no WebSocket.
    Used when PriceFeedManager has not been started (unit tests, one-off calls).
    """
    _TTL = 90
    _prices: dict[str, float] = {}
    _fetched_at: float = 0.0
    _lock = asyncio.Lock()
    _COINGECKO_URL = (
        "https://api.coingecko.com/api/v3/simple/price"
        "?ids=bitcoin,ethereum,solana,ripple,dogecoin"
        "&vs_currencies=usd"
    )
    _ID_MAP = {
        "BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana",
        "XRP": "ripple",  "DOGE": "dogecoin",
    }

    @classmethod
    async def get(cls, symbol: str) -> Optional[float]:
        sym = symbol.upper()
        async with cls._lock:
            if time.monotonic() - cls._fetched_at > cls._TTL or not cls._prices:
                await cls._refresh()
        return cls._prices.get(sym)

    @classmethod
    async def _refresh(cls) -> None:
        try:
            def _get() -> dict:
                req = urllib.request.Request(
                    cls._COINGECKO_URL,
                    headers={"User-Agent": "KalshiBot/4.9.0-MASTER-AUTO"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode())
            data = await asyncio.to_thread(_get)
            new = {}
            for sym, cg_id in cls._ID_MAP.items():
                val = (data.get(cg_id) or {}).get("usd")
                if val is not None:
                    new[sym] = float(val)
            if new:
                cls._prices = new
                cls._fetched_at = time.monotonic()
                logger.debug("CoinGecko prices refreshed: %s", new)
        except Exception as exc:
            logger.debug("CoinGecko price refresh failed: %s", exc)


_price_cache = _CryptoPriceCache()


async def get_crypto_price(symbol: str) -> Optional[float]:
    """
    Unified crypto price resolver — tries PriceFeedManager first, then
    falls back to the legacy CoinGecko REST cache.

    Returns the USD price as a float, or None if unavailable.
    """
    sym = symbol.upper()
    # Try the live feed manager first (zero-latency cache hit when running)
    try:
        from price_feed import price_feed_manager
        if price_feed_manager.is_running:
            tick = price_feed_manager.get_price(sym)
            if tick and tick.age_ms() < 60_000:   # accept ticks < 60 s old
                logger.debug(
                    "price_feed[%s] → $%.2f via %s (%d ms old)",
                    sym, tick.price, tick.source, tick.age_ms(),
                )
                return tick.price
    except (ImportError, Exception) as exc:
        logger.debug("PriceFeedManager unavailable: %s", exc)

    # Fallback: legacy CoinGecko REST cache
    return await _price_cache.get(sym)


# ─── Gemini Eye (primary scanner) ────────────────────────────────────────────
async def _gemini_mathematical_edge_for_model(
    market: Market, model_id: str
) -> Optional[tuple[float, float]]:
    """
    Shared math-edge scan using direct Gemini API (GOOGLE_API_KEY).
    Used by primary Eye, Flash-Lite sniper, and any Gemini-backed math scan.
    """
    if not getattr(config, "GOOGLE_API_KEY", ""):
        return None
    implied = market.yes_ask / 100.0
    core = (
        f"ticker={market.ticker} title={market.title!r} yes_bid={market.yes_bid} yes_ask={market.yes_ask} "
        f"implied_yes={implied:.4f} "
        'json_only={"probability":0.xx} YES_prob_[0,1]'
    )
    sys_inst = prompts.system_instruction(core)
    try:
        client = BaseAgent._get_gemini_client()
        max_out = int(getattr(config, "GEMINI_EYE_MAX_OUTPUT_TOKENS", 64))
        response = await client.aio.models.generate_content(
            model=model_id,
            contents=prompts.gemini_user_placeholder(),
            config=genai_types.GenerateContentConfig(
                system_instruction=sys_inst,
                max_output_tokens=max_out,
            ),
        )
        _record_gemini_usage(model_id, response)
        text = (getattr(response, "text", None) or "").strip()
        match = re.search(r"\{[^{}]*\"probability\"[^{}]*\}", text)
        if not match:
            match = re.search(r"\b(0?\.\d+)\b", text)
            prob = float(match.group(1)) if match else 0.5
        else:
            data = json.loads(match.group())
            prob = float(data.get("probability", 0.5))
        prob = max(0.0, min(1.0, prob))
        edge = abs(prob - implied)
        return (edge, prob)
    except Exception as exc:
        logger.debug("Gemini Eye scan failed for %s (model=%s): %s", market.ticker, model_id, exc)
        return None


async def gemini_scan_mathematical_edge(market: Market) -> Optional[tuple[float, float]]:
    """
    Primary Eye: GEMINI_EYE_MODEL (default 1.5 Flash 8B) — math edge vs implied YES from order book.
    Returns (edge, prob_yes) or None on failure / missing key.
    """
    mid = getattr(config, "GEMINI_EYE_MODEL", "gemini-1.5-flash-8b")
    return await _gemini_mathematical_edge_for_model(market, mid)


async def gemini_sniper_scan_mathematical_edge(market: Market) -> Optional[tuple[float, float]]:
    """
    Phase 0 Scout / Sniper Eye math-edge scan.
    - With direct GOOGLE_API_KEY: GEMINI_SNIPER_MODEL (+ optional GEMINI_SNIPER_FALLBACK_MODEL),
      then optional OpenRouter Phase0 model if Gemini legs fail but OPENROUTER_API_KEY is set.
    - Without direct Google key: OPENROUTER_PHASE0_SCOUT_MODEL via OpenAI-compatible OpenRouter API.
    """
    sniper = getattr(config, "GEMINI_SNIPER_MODEL", "gemini-2.5-flash-lite")
    scout_max = int(getattr(config, "GEMINI_SCOUT_MAX_OUTPUT_TOKENS", 64))
    scout_or = getattr(config, "OPENROUTER_PHASE0_SCOUT_MODEL", "google/gemini-2.0-flash-001")
    has_google = bool(getattr(config, "GOOGLE_API_KEY", "").strip())
    has_or = bool(getattr(config, "OPENROUTER_API_KEY", "").strip())
    has_anthropic = bool(getattr(config, "ANTHROPIC_API_KEY", "").strip())
    bypass_or = bool(getattr(config, "SCOUT_BYPASS_OPENROUTER", False))

    async def _anthropic_mathematical_edge_for_model(model_id: str) -> Optional[tuple[float, float]]:
        """
        Low-latency Scout via direct Anthropic API (bypasses OpenRouter).
        Returns (edge, prob_yes) or None.
        """
        if not has_anthropic:
            return None
        implied = market.yes_ask / 100.0
        core = (
            f"ticker={market.ticker} title={market.title!r} yes_bid={market.yes_bid} yes_ask={market.yes_ask} "
            f"implied_yes={implied:.4f} "
            'json_only={"probability":0.xx} YES_prob_[0,1]'
        )
        sys_inst = prompts.system_instruction(core)
        try:
            client = anthropic.AsyncAnthropic(api_key=getattr(config, "ANTHROPIC_API_KEY", ""))
            msg = await client.messages.create(
                model=model_id,
                max_tokens=int(scout_max),
                system=sys_inst,
                messages=[{"role": "user", "content": prompts.gemini_user_placeholder()}],
            )
            parts = getattr(msg, "content", None) or []
            text = ""
            for p in parts:
                t = getattr(p, "text", None)
                if t:
                    text += str(t)
            text = (text or "").strip()
            match = re.search(r"\{[^{}]*\"probability\"[^{}]*\}", text)
            if not match:
                match = re.search(r"\b(0?\.\d+)\b", text)
                prob = float(match.group(1)) if match else 0.5
            else:
                data = json.loads(match.group())
                prob = float(data.get("probability", 0.5))
            prob = max(0.0, min(1.0, prob))
            edge = abs(prob - implied)
            return (edge, prob)
        except Exception as exc:
            logger.debug("Anthropic Scout failed for %s (model=%s): %s", market.ticker, model_id, exc)
            return None

    pref = (getattr(config, "SCOUT_FASTPATH_PROVIDER", "") or "").strip().lower()
    if not pref:
        pref = "google" if has_google else "anthropic" if has_anthropic else "openrouter"

    if has_google:
        if pref == "google":
            result = await _gemini_mathematical_edge_for_model(market, sniper)
            if result is not None:
                return result
            fb = (getattr(config, "GEMINI_SNIPER_FALLBACK_MODEL", "") or "").strip()
            if fb and fb != sniper:
                logger.warning(
                    "Gemini sniper %s unavailable for %s — retrying scout with %s",
                    sniper,
                    market.ticker,
                    fb,
                )
                result = await _gemini_mathematical_edge_for_model(market, fb)
                if result is not None:
                    return result
            if has_anthropic:
                am = (getattr(config, "ANTHROPIC_SCOUT_MODEL", "") or "").strip() or getattr(config, "CLAUDE_MODEL", "")
                result = await _anthropic_mathematical_edge_for_model(am)
                if result is not None:
                    return result
            if bypass_or:
                return None
        elif pref == "anthropic" and has_anthropic:
            am = (getattr(config, "ANTHROPIC_SCOUT_MODEL", "") or "").strip() or getattr(config, "CLAUDE_MODEL", "")
            result = await _anthropic_mathematical_edge_for_model(am)
            if result is not None:
                return result
            result = await _gemini_mathematical_edge_for_model(market, sniper)
            if result is not None:
                return result
            if bypass_or:
                return None
        # Else: fall through to OpenRouter if allowed/available.

    if has_or:
        try:
            return await openrouter_eye_for_model(market, scout_or, max_tokens=scout_max)
        except OpenRouterSiphonError as exc:
            _schedule_openrouter_siphon_alert()
            logger.warning(
                "[OR] Phase0 Scout siphon — %s: %s", market.ticker, exc
            )
            return None
        except Exception as exc:
            logger.debug("OpenRouter Phase0 Scout failed for %s: %s", market.ticker, exc)
            return None
    return None


def get_quantitative_edge(ticker: str, kalshi_price: float, poly_price: float) -> Optional[dict[str, Any]]:
    """
    Pure-math arb detector for standard crypto-paired markets.

    Inputs are in *cents* on a 0–100 scale:
      - kalshi_price: Kalshi mid (YES) in cents (e.g. 37.5)
      - poly_price:   Polymarket mid (YES) in cents (e.g. 33.0)

    Returns:
      - None if not a math-path candidate
      - dict with instruction fields for fixed-clip execution (no Kelly/conviction dependency)
    """
    # Target high-liquidity crypto arbs
    t = (ticker or "").upper().strip()
    if not any(t.startswith(p) for p in ["KXBTC", "KXETH", "KXSOL", "KXXRP", "KXDOGE"]):
        return None  # Not a math-path candidate

    try:
        k = float(kalshi_price)
        p = float(poly_price)
    except (TypeError, ValueError):
        return None

    # Edge = Absolute difference in cents (0-100)
    edge = abs(k - p)

    if edge >= 4.0:  # 4 cent minimum threshold
        side_uc = "YES" if k < p else "NO"
        # Keep a bot-friendly normalized side too.
        side_norm = "yes" if side_uc == "YES" else "no"
        return {
            "action": "EXECUTE",
            "side": side_uc,
            "recommended_side": side_norm,
            "edge_cents": edge,
            "fixed_clip_usd": float(getattr(config, "MAX_BET_SIZE_USD", 15.0)),
            "reasoning": f"[MATH-SNIPER] Pure Arb: {edge:.1f}c edge detected",
        }
    return {
        "action": "SKIP",
        "reasoning": "Insufficent math edge",
        "side": None,
        "recommended_side": None,
        "edge_cents": edge,
    }


@dataclass
class EyeScanResult:
    """Unified math-edge Eye scan (SENTINEL-X parallel DeepSeek + Gemini Sniper)."""

    edge: float
    prob_yes: float
    judgment_size_multiplier: float = 1.0


async def openrouter_eye_for_model(
    market: Market, or_model: str, *, max_tokens: Optional[int] = None
) -> Optional[tuple[float, float]]:
    """
    OpenRouter math-edge Eye for a specific model id.
    Raises OpenRouterSiphonError on 402/429/5xx so caller can alert + fall back to Gemini.
    """
    if not getattr(config, "OPENROUTER_API_KEY", ""):
        return None
    client = _get_openrouter_client()
    if not client:
        return None
    implied = market.yes_ask / 100.0
    core = (
        f"ticker={market.ticker} title={market.title!r} yes_bid={market.yes_bid} yes_ask={market.yes_ask} "
        f"implied_yes={implied:.4f} "
        'json_only={"probability":0.xx} YES_prob_[0,1]'
    )
    sys_inst = prompts.system_instruction(core)
    max_out = int(
        max_tokens
        if max_tokens is not None
        else getattr(config, "GEMINI_EYE_MAX_OUTPUT_TOKENS", 64)
    )
    try:
        response = await client.chat.completions.create(
            model=or_model,
            messages=[
                {"role": "system", "content": sys_inst},
                {"role": "user", "content": prompts.gemini_user_placeholder()},
            ],
            max_tokens=max_out,
            extra_body=_openrouter_completion_extra_body(),
        )
    except Exception as exc:
        if isinstance(APIStatusError, type) and isinstance(exc, APIStatusError):
            if _openrouter_triggers_siphon(exc):
                raise OpenRouterSiphonError(str(exc)[:200]) from exc
        elif _openrouter_triggers_siphon(exc):
            raise OpenRouterSiphonError(str(exc)[:200]) from exc
        logger.debug("OpenRouter Eye failed for %s (model=%s): %s", market.ticker, or_model, exc)
        return None
    _record_openrouter_from_completion(or_model, response)
    if not getattr(response, "choices", None):
        logger.debug("OpenRouter Eye empty choices for %s (model=%s)", market.ticker, or_model)
        return None
    msg0 = response.choices[0].message
    text = ((getattr(msg0, "content", None) or "") if msg0 else "").strip()
    match = re.search(r"\{[^{}]*\"probability\"[^{}]*\}", text)
    if not match:
        match = re.search(r"\b(0?\.\d+)\b", text)
        prob = float(match.group(1)) if match else 0.5
    else:
        data = json.loads(match.group())
        prob = float(data.get("probability", 0.5))
    prob = max(0.0, min(1.0, prob))
    edge = abs(prob - implied)
    return (edge, prob)


async def openrouter_scan_mathematical_edge(market: Market) -> Optional[tuple[float, float]]:
    """OpenRouter Trinity — Scout (OR_EYE)."""
    or_model = getattr(config, "OPENROUTER_OR_EYE", "google/gemini-2.0-flash-001")
    return await openrouter_eye_for_model(market, or_model)


async def openrouter_deepseek_eye_scan(market: Market) -> Optional[tuple[float, float]]:
    """SENTINEL-X: DeepSeek-class OpenRouter Eye (parallel with Gemini Sniper)."""
    or_model = getattr(config, "OPENROUTER_DEEPSEEK_EYE_MODEL", "deepseek/deepseek-chat")
    return await openrouter_eye_for_model(market, or_model)


async def sentinel_parallel_eye_scan(market: Market) -> Optional[EyeScanResult]:
    """
    Launch OpenRouter DeepSeek Eye and Gemini Sniper Eye concurrently.
    If both return YES probs and |p1 - p2| > threshold, set judgment_size_multiplier to halving factor.
    """
    if not getattr(config, "OPENROUTER_API_KEY", ""):
        return None
    if not getattr(config, "GOOGLE_API_KEY", ""):
        return None

    async def _ds_safe() -> Optional[tuple[float, float]]:
        try:
            return await openrouter_deepseek_eye_scan(market)
        except OpenRouterSiphonError:
            _schedule_openrouter_siphon_alert()
            logger.warning("[OR→GEMINI] Eye siphon (parallel DeepSeek leg) — %s", market.ticker)
            return None
        except Exception as exc:
            logger.debug("Parallel DeepSeek Eye failed for %s: %s", market.ticker, exc)
            return None

    raw_ds, raw_sn = await asyncio.gather(
        _ds_safe(),
        gemini_sniper_scan_mathematical_edge(market),
        return_exceptions=True,
    )

    def _norm_pair(label: str, x: Any) -> Optional[tuple[float, float]]:
        if isinstance(x, Exception):
            logger.debug("Parallel Eye %s leg: %s", label, x)
            return None
        return x

    ds = _norm_pair("DeepSeek", raw_ds)
    sn = _norm_pair("GeminiSniper", raw_sn)
    implied = market.yes_ask / 100.0
    disagree = float(config.SENTINEL_JUDGMENT_DISAGREE_THRESHOLD)
    half_mult = float(config.SENTINEL_JUDGMENT_SIZE_HALVING)

    p_ds = ds[1] if ds else None
    p_sn = sn[1] if sn else None

    if p_ds is not None and p_sn is not None:
        jm = half_mult if abs(p_ds - p_sn) > disagree else 1.0
        prob = (p_ds + p_sn) / 2.0
        edge = abs(prob - implied)
        if jm < 1.0:
            logger.info(
                "  [SENTINEL-JUDGMENT] %s — |ΔYES_prob|=%.3f > %.0f%% → size × %.0f%%",
                market.ticker,
                abs(p_ds - p_sn),
                disagree * 100,
                jm * 100,
            )
        return EyeScanResult(edge=edge, prob_yes=prob, judgment_size_multiplier=jm)
    if ds is not None:
        return EyeScanResult(edge=ds[0], prob_yes=ds[1], judgment_size_multiplier=1.0)
    if sn is not None:
        return EyeScanResult(edge=sn[0], prob_yes=sn[1], judgment_size_multiplier=1.0)
    return None


# ─── Groq / SiliconFlow Eye failovers ──────────────────────────────────────────
# Mathematical Edge only: Price vs. Probability. If edge < GROQ_EDGE_THRESHOLD (12%),
# return None so caller can skip; otherwise return (edge, prob_yes) to pass to Brain (Gemini).

_groq_client: Optional[Any] = None

def _get_groq_client():
    global _groq_client
    if _groq_client is None and _GROQ_AVAILABLE and config.GROQ_API_KEY:
        _groq_client = Groq(api_key=config.GROQ_API_KEY)
    return _groq_client


async def groq_scan_mathematical_edge(market: Market) -> Optional[tuple[float, float]]:
    """
    Primary Scanner: Groq estimates YES probability from title + price only.
    Returns (edge, prob_yes) where edge = |prob_yes - implied_yes|, or None if disabled/failed.
    Used to terminate early (skip Gemini) when edge < 12%.
    """
    if not _GROQ_AVAILABLE or not config.GROQ_API_KEY:
        return None
    client = _get_groq_client()
    if not client:
        return None
    implied = market.yes_ask / 100.0
    user_msg = (
        f"Market: {market.title}. Ticker: {market.ticker}. "
        f"YES bid={market.yes_bid}¢ ask={market.yes_ask}¢. "
        "Estimate the true probability of YES (0.0 to 1.0). "
        "Reply with ONLY valid JSON: {\"probability\": 0.xx}. No explanation."
    )
    try:
        def _call():
            r = client.chat.completions.create(
                model=config.GROQ_MODEL,
                messages=[{"role": "user", "content": user_msg}],
                max_tokens=64,
            )
            return (r.choices[0].message.content or "").strip()

        text = await asyncio.to_thread(_call)
        match = re.search(r"\{[^{}]*\"probability\"[^{}]*\}", text)
        if not match:
            match = re.search(r"\b(0?\.\d+)\b", text)
            prob = float(match.group(1)) if match else 0.5
        else:
            data = json.loads(match.group())
            prob = float(data.get("probability", 0.5))
        prob = max(0.0, min(1.0, prob))
        edge = abs(prob - implied)
        return (edge, prob)
    except Exception as exc:
        if GroqRateLimitError is not None and isinstance(exc, GroqRateLimitError):
            raise
        s = str(exc).lower()
        if "429" in s or getattr(exc, "status_code", None) == 429:
            raise
        if isinstance(exc, (OSError, ConnectionError)):
            raise
        logger.debug("Groq scan failed for %s: %s", market.ticker, exc)
        return None


_siliconflow_client: Optional[Any] = None

def _get_siliconflow_client():
    """OpenAI-compatible client pointed at SiliconFlow (tertiary Eye)."""
    global _siliconflow_client
    if _siliconflow_client is None and _OPENAI_AVAILABLE and AsyncOpenAI is not None and getattr(config, "SILICONFLOW_API_KEY", ""):
        _siliconflow_client = AsyncOpenAI(
            api_key=config.SILICONFLOW_API_KEY,
            base_url=getattr(config, "SILICONFLOW_BASE_URL", "https://api.siliconflow.cn/v1"),
            http_client=_shared_ai_httpx_client(),
        )
    return _siliconflow_client


async def siliconflow_scan_mathematical_edge(market: Market) -> Optional[tuple[float, float]]:
    """
    Tertiary Eye: SiliconFlow (DeepSeek V3) — ultra-fast for 5s market scans.
    Returns (edge, prob_yes) or None. Latency logged for benchmarking.
    """
    if not _OPENAI_AVAILABLE or not getattr(config, "SILICONFLOW_API_KEY", ""):
        return None
    client = _get_siliconflow_client()
    if not client:
        return None
    implied = market.yes_ask / 100.0
    user_msg = (
        f"Market: {market.title}. Ticker: {market.ticker}. "
        f"YES bid={market.yes_bid}¢ ask={market.yes_ask}¢. "
        "Estimate the true probability of YES (0.0 to 1.0). "
        "Reply with ONLY valid JSON: {\"probability\": 0.xx}. No explanation."
    )
    t0 = time.perf_counter()
    try:
        r = await client.chat.completions.create(
            model=getattr(config, "SILICONFLOW_MODEL", "deepseek-ai/DeepSeek-V3"),
            messages=[{"role": "user", "content": user_msg}],
            max_tokens=64,
        )
        execution_time_ms = (time.perf_counter() - t0) * 1000
        logger.info("[SILICONFLOW BENCHMARK] %s — execution_time=%.1f ms", market.ticker, execution_time_ms)
        text = (r.choices[0].message.content or "").strip()
        match = re.search(r"\{[^{}]*\"probability\"[^{}]*\}", text)
        if not match:
            match = re.search(r"\b(0?\.\d+)\b", text)
            prob = float(match.group(1)) if match else 0.5
        else:
            data = json.loads(match.group())
            prob = float(data.get("probability", 0.5))
        prob = max(0.0, min(1.0, prob))
        edge = abs(prob - implied)
        return (edge, prob)
    except Exception as exc:
        execution_time_ms = (time.perf_counter() - t0) * 1000
        logger.debug("[SILICONFLOW] %s failed after %.1f ms: %s", market.ticker, execution_time_ms, exc)
        return None


def _is_eye_failover_error(exc: BaseException) -> bool:
    """True if we should failover to backup Eye (429 / rate limit / connection)."""
    if GroqRateLimitError is not None and isinstance(exc, GroqRateLimitError):
        return True
    s = str(exc).lower()
    if "429" in s or "rate" in s or "limit" in s:
        return True
    if getattr(exc, "status_code", None) == 429:
        return True
    if isinstance(exc, (OSError, ConnectionError)):
        return True
    return False


async def scan_mathematical_edge(market: Market) -> Optional[EyeScanResult]:
    """
    Unified Eye: SENTINEL-X parallel (DeepSeek OR + Gemini Sniper) when enabled, else
    OpenRouter Scout → Gemini Eye → Gemini sniper → Groq → SiliconFlow.
    Returns EyeScanResult or None.
    """
    global _eye_failover_count

    def _wrap(t: Optional[tuple[float, float]], jm: float = 1.0) -> Optional[EyeScanResult]:
        if t is None:
            return None
        return EyeScanResult(edge=t[0], prob_yes=t[1], judgment_size_multiplier=jm)

    # Gemini stack degraded (quota / preflight): avoid Gemini Eye calls; OpenRouter-first.
    if is_gemini_stack_degraded() and getattr(config, "OPENROUTER_API_KEY", ""):
        if getattr(config, "OPENROUTER_TRINITY_PRIMARY", True):
            try:
                result = await openrouter_scan_mathematical_edge(market)
                w = _wrap(result)
                if w is not None:
                    return w
            except OpenRouterSiphonError:
                _schedule_openrouter_siphon_alert()
                logger.warning("[EYE] OpenRouter Scout failed (siphon) — trying Groq/SiliconFlow for %s", market.ticker)
            except Exception as exc:
                logger.warning(
                    "[EYE] OpenRouter-only Eye failed for %s: %s", market.ticker, str(exc)[:100]
                )
        try:
            result = await groq_scan_mathematical_edge(market)
            if result is not None:
                _eye_failover_count += 1
                return _wrap(result)
        except Exception as exc:
            if not _is_eye_failover_error(exc):
                logger.debug("Groq scan (degraded stack) for %s: %s", market.ticker, exc)
        if getattr(config, "SILICONFLOW_API_KEY", ""):
            result = await siliconflow_scan_mathematical_edge(market)
            if result is not None:
                _eye_failover_count += 1
                return _wrap(result)
        logger.warning("[EYE] Degraded stack: no Eye result for %s (OpenRouter/Groq/SF exhausted)", market.ticker)
        return None

    if getattr(config, "SENTINEL_X_PARALLEL_EYE", True):
        par = await sentinel_parallel_eye_scan(market)
        if par is not None:
            return par

    if getattr(config, "OPENROUTER_TRINITY_PRIMARY", True) and getattr(config, "OPENROUTER_API_KEY", ""):
        try:
            result = await openrouter_scan_mathematical_edge(market)
            w = _wrap(result)
            if w is not None:
                return w
        except OpenRouterSiphonError:
            _schedule_openrouter_siphon_alert()
            logger.warning("[OR→GEMINI] Eye siphon — using Gemini credits for %s", market.ticker)
        except Exception as exc:
            logger.debug("OpenRouter Eye chain skip for %s: %s", market.ticker, exc)
    result = await gemini_scan_mathematical_edge(market)
    if result is not None:
        return _wrap(result)
    result = await gemini_sniper_scan_mathematical_edge(market)
    if result is not None:
        _eye_failover_count += 1
        logger.debug("[EYE] Gemini primary → Gemini Flash-Lite sniper for %s", market.ticker)
        return _wrap(result)
    try:
        result = await groq_scan_mathematical_edge(market)
        if result is not None:
            _eye_failover_count += 1
            logger.debug("[EYE] → Groq failover for %s", market.ticker)
            return _wrap(result)
    except Exception as exc:
        if not _is_eye_failover_error(exc):
            logger.debug("Groq scan error (non-failover) for %s: %s", market.ticker, exc)
    if getattr(config, "SILICONFLOW_API_KEY", ""):
        logger.info("[SENTRY] Gemini Eye+Sniper+Groq unavailable. Trying SiliconFlow tertiary Eye.")
        result = await siliconflow_scan_mathematical_edge(market)
        if result is not None:
            _eye_failover_count += 1
            logger.debug("[EYE] → SiliconFlow failover for %s", market.ticker)
            return _wrap(result)
    logger.warning("[SENTRY] All Eyes unavailable (Gemini/Groq/SiliconFlow). Scan skipped for %s", market.ticker)
    return None


_openrouter_client: Optional[Any] = None

def _get_openrouter_client():
    """OpenAI-compatible client pointed at OpenRouter (base_url)."""
    global _openrouter_client
    if _openrouter_client is None and _OPENAI_AVAILABLE and AsyncOpenAI is not None and getattr(config, "OPENROUTER_API_KEY", ""):
        _ref = getattr(config, "OPENROUTER_HTTP_REFERER", "") or "https://kalshi.com"
        _title = getattr(config, "OPENROUTER_APP_TITLE", "KalshiBot")
        _openrouter_client = AsyncOpenAI(
            api_key=config.OPENROUTER_API_KEY,
            base_url=OPENROUTER_BASE_URL,
            http_client=_shared_ai_httpx_client(),
            default_headers={
                "HTTP-Referer": _ref,
                "X-Title": _title,
            },
        )
    return _openrouter_client


async def openrouter_preflight_ping() -> tuple[bool, str]:
    """
    Minimal OpenRouter completion for boot-time health. Returns (ok, error_summary).
    """
    if not getattr(config, "OPENROUTER_API_KEY", ""):
        return False, "no OPENROUTER_API_KEY"
    client = _get_openrouter_client()
    if not client:
        return False, "OpenRouter client unavailable"
    model = getattr(config, "OPENROUTER_OR_EYE", "google/gemini-2.0-flash-001")
    try:
        r = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Reply with exactly: OK"}],
            max_tokens=8,
            extra_body=_openrouter_completion_extra_body(),
        )
        _record_openrouter_from_completion(model, r)
        return True, ""
    except Exception as exc:
        s = (str(exc) or "")[:120]
        return False, s


async def openrouter_brain_validate(
    market_data: tuple[Market, Optional[OrderBook]],
) -> Optional[tuple[float, dict[str, float], dict[str, str]]]:
    """
    Emergency Brain Failover: call OpenRouter (openrouter/auto = best free model) for validation.
    Uses OpenAI Python library with base_url=https://openrouter.ai/api/v1.
    market_data = (market, orderbook). Returns (consensus_score, agent_scores, agent_reasoning) or None.
    """
    market, orderbook = market_data[0], market_data[1] if len(market_data) > 1 else None
    if not getattr(config, "OPENROUTER_API_KEY", ""):
        return None
    client = _get_openrouter_client()
    if not client:
        return None
    ob_line = ""
    if orderbook and getattr(orderbook, "bids", None) and getattr(orderbook, "asks", None):
        ob_line = (
            f" ob_bid={orderbook.bids[0][0] if orderbook.bids else 'NA'} "
            f"ob_ask={orderbook.asks[0][0] if orderbook.asks else 'NA'}"
        )
    sys_raw = 'YES_prob_0-1 json {"probability":0.xx,"reasoning":"<short>"}'
    user_raw = (
        f"title={market.title!r} ticker={market.ticker} yes_bid={market.yes_bid} yes_ask={market.yes_ask}{ob_line}"
    )
    system_one = prompts.system_instruction(f"{sys_raw} | {user_raw}")
    _obr_model = (
        getattr(config, "OPENROUTER_OR_QUANT", "deepseek/deepseek-chat")
        if getattr(config, "OPENROUTER_TRINITY_PRIMARY", True)
        else OPENROUTER_AUTO_MODEL
    )
    try:
        r = await client.chat.completions.create(
            model=_obr_model,
            messages=[
                {"role": "system", "content": system_one},
                {"role": "user", "content": prompts.gemini_user_placeholder()},
            ],
            max_tokens=256,
            extra_body=_openrouter_completion_extra_body(),
        )
        global _openrouter_last_success, _openrouter_last_error
        _openrouter_last_success = time.monotonic()
        _openrouter_last_error = None
        _record_openrouter_from_completion(_obr_model, r)
        text = (r.choices[0].message.content or "").strip()
        prob = 0.5
        reasoning = "OpenRouter failover"
        match = re.search(r"\"probability\"\s*:\s*([0-9.]+)", text)
        if match:
            prob = float(match.group(1))
        re_match = re.search(r"\"reasoning\"\s*:\s*\"([^\"]*)\"", text)
        if re_match:
            reasoning = (re_match.group(1) or reasoning)[:200]
        if not match:
            m = re.search(r"\b(0?\.\d+)\b", text)
            if m:
                prob = float(m.group(1))
        prob = max(0.0, min(1.0, prob))
        agent_scores = {"openrouter_failover": prob}
        agent_reasoning = {"openrouter_failover": reasoning}
        return (prob, agent_scores, agent_reasoning)
    except Exception as exc:
        _openrouter_last_error = str(exc)[:120]
        if _openrouter_triggers_siphon(exc):
            _schedule_openrouter_siphon_alert()
        logger.debug("openrouter_brain_validate failed for %s: %s", market.ticker, exc)
        return None


async def fallback_brain_validate(
    market: Market, orderbook: Optional[OrderBook] = None
) -> Optional[tuple[float, dict[str, float], dict[str, str]]]:
    """Alias: Emergency Brain Failover (calls openrouter_brain_validate with (market, orderbook))."""
    return await openrouter_brain_validate((market, orderbook))


def _is_altcoin_market(ticker: str) -> bool:
    """True if market is ETH, SOL, or XRP (multi-provider Eden AI path)."""
    u = (ticker or "").upper()
    return any(u.startswith(p) for p in ALTCOIN_PREFIXES)


async def call_eden_ai(
    system_prompt: str,
    user_prompt: str,
    providers: Optional[str] = None,
    max_tokens: int = 256,
) -> Optional[str]:
    """
    Eden AI Text Generation with Smart Routing (v3).
    Uses router_candidates: google, anthropic, openai for max uptime.
    Returns generated text or None on failure.
    """
    api_key = getattr(config, "EDEN_AI_API_KEY", "")
    if not api_key:
        return None
    prov = providers or getattr(config, "EDEN_AI_PROVIDERS", "google,anthropic,openai")
    # Map provider names to Eden model IDs for router_candidates
    prov_to_model = {
        "google": "google/gemini-2.0-flash-001",
        "anthropic": "anthropic/claude-3-5-haiku",
        "openai": "openai/gpt-4o-mini",
    }
    candidates = []
    for p in prov.replace(" ", "").split(","):
        if p.lower() in prov_to_model:
            candidates.append(prov_to_model[p.lower()])
    if not candidates:
        candidates = list(prov_to_model.values())
    parts = [p.strip() for p in (system_prompt, user_prompt) if p and str(p).strip()]
    merged = " | ".join(parts)
    wrapped = prompts.system_instruction(merged)
    payload = {
        "model": "@edenai",
        "router_candidates": candidates,
        "messages": [
            {"role": "system", "content": wrapped},
            {"role": "user", "content": prompts.gemini_user_placeholder()},
        ],
        "max_tokens": max_tokens,
        "temperature": 0.3,
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(
                float(config.HTTP_TIMEOUT_SECONDS),
                connect=float(config.HTTP_CONNECT_TIMEOUT_SECONDS),
            ),
            trust_env=False,
        ) as client:
            r = await client.post(
                EDEN_AI_CHAT_URL,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=payload,
            )
            r.raise_for_status()
            data = r.json()
            choices = (data or {}).get("choices") or []
            if choices and isinstance(choices[0], dict):
                msg = choices[0].get("message") or {}
                content = msg.get("content") or msg.get("text")
                if content:
                    return str(content).strip()
            # Fallback: per-provider response (v2-style)
            for key, result in (data or {}).items():
                if isinstance(result, dict) and not result.get("error"):
                    gen = result.get("message", {}).get("content") or result.get("generated_text") or result.get("text")
                    if gen:
                        return str(gen).strip()
            return None
    except Exception as exc:
        logger.debug("call_eden_ai failed: %s", exc)
        return None


async def eden_ai_brain_validate(
    market_data: tuple[Market, Optional[OrderBook]],
) -> Optional[tuple[float, dict[str, float], dict[str, str]]]:
    """
    Eden AI Brain: tertiary failover + Multi-Asset (KXETH/KXSOL/KXXRP) primary.
    Uses Smart Routing (google, anthropic, openai) for consensus.
    Returns (consensus_score, agent_scores, agent_reasoning) or None.
    """
    market, orderbook = market_data[0], market_data[1] if len(market_data) > 1 else None
    sys_raw = 'YES_prob_0-1 json {"probability":0.xx,"reasoning":"<short>"}'
    ob_line = ""
    if orderbook and getattr(orderbook, "bids", None) and getattr(orderbook, "asks", None):
        ob_line = (
            f" ob_bid={orderbook.bids[0][0] if orderbook.bids else 'NA'} "
            f"ob_ask={orderbook.asks[0][0] if orderbook.asks else 'NA'}"
        )
    user_raw = (
        f"title={market.title!r} ticker={market.ticker} yes_bid={market.yes_bid} yes_ask={market.yes_ask}{ob_line}"
    )
    text = await call_eden_ai(sys_raw, user_raw)
    if not text:
        return None
    prob = 0.5
    reasoning = "Eden AI multi-provider"
    match = re.search(r"\"probability\"\s*:\s*([0-9.]+)", text)
    if match:
        prob = float(match.group(1))
    re_match = re.search(r"\"reasoning\"\s*:\s*\"([^\"]*)\"", text)
    if re_match:
        reasoning = (re_match.group(1) or reasoning)[:200]
    if not match:
        m = re.search(r"\b(0?\.\d+)\b", text)
        if m:
            prob = float(m.group(1))
    prob = max(0.0, min(1.0, prob))
    return (prob, {"eden_ai": prob}, {"eden_ai": reasoning})


# ─── Result types ─────────────────────────────────────────────────────────────

@dataclass
class AgentResult:
    name: str
    probability: float        # 0.0–1.0 (YES win probability)
    confidence: float         # 0.0–1.0 (how confident the agent is)
    reasoning: str            # short explanation
    raw_response: str         # raw LLM response
    inference_source: str = "GEMINI_CLOUD"
    error: Optional[str] = None


@dataclass
class ConsensusResult:
    ticker: str
    action: str               # "buy_yes" | "buy_no" | "skip"
    consensus_score: float    # weighted probability
    agent_scores: dict[str, float]
    agent_reasoning: dict[str, str]
    recommended_side: str     # "yes" | "no"
    recommended_price: int    # cents
    inference_source: str = "GEMINI_CLOUD"
    decision_tag: str = ""    # "[GEMINI VALIDATED]" | "[CLAUDE VERIFIED]" | "[GEMINI PRESCREENED]" | "[CLAUDE REJECTED]"
    validator: str = "gemini" # "gemini" | "claude"
    gemini_score: Optional[float] = None  # raw Gemini phase-1 weighted score
    claude_score: Optional[float] = None  # Claude validator probability (if called)
    # SENTINEL-X: parallel Eye disagreement → halve size (default 1.0)
    judgment_size_multiplier: float = 1.0


# ─── Module-level Discord alert callback ──────────────────────────────────────
# Set by bot.py via set_alert_callback() after AlertManager is initialised.
# Used by ConsensusEngine to fire a Discord alert when Claude credits run out.
_alert_fn: Optional[Any] = None  # async callable(str) → None

# Daily report: Gemini API call count (reset when Market Close Report is sent)
_gemini_calls_since_report: int = 0

def get_gemini_calls_since_report() -> int:
    return _gemini_calls_since_report

def reset_gemini_calls_since_report() -> None:
    global _gemini_calls_since_report
    _gemini_calls_since_report = 0

def set_alert_callback(fn: Any) -> None:
    """Register an async callable for Discord alerts (called with a message string)."""
    global _alert_fn
    _alert_fn = fn


def _is_failover_active() -> bool:
    """True if we're in Gemini failover (use DeepSeek for Brain when edge > 15%)."""
    return time.monotonic() < _gemini_failover_until


# Gemini unavailable (429 / preflight / health) — OpenRouter covers Eye+Brain until recovery.
_gemini_stack_degraded: bool = False


def set_gemini_stack_degraded(v: bool) -> None:
    global _gemini_stack_degraded
    _gemini_stack_degraded = bool(v)


def is_gemini_stack_degraded() -> bool:
    return _gemini_stack_degraded


async def check_primary_health() -> bool:
    """
    Test Gemini once (throttled to once per hour). If it passes, clear failover and return True.
    Call from bot once per hour to reset to Gemini as soon as quota is restored.
    """
    global _last_health_check_mono, _gemini_failover_until
    now = time.monotonic()
    if _last_health_check_mono > 0 and (now - _last_health_check_mono) < HEALTH_CHECK_INTERVAL_SECONDS:
        return not _is_failover_active()
    _last_health_check_mono = now
    if not config.GOOGLE_API_KEY:
        if getattr(config, "OPENROUTER_API_KEY", ""):
            set_gemini_stack_degraded(True)
        return False
    try:
        client = BaseAgent._get_gemini_client()
        _hc_model = getattr(config, "GEMINI_EMERGENCY_MODEL", "gemini-1.5-flash")
        sys_inst = prompts.system_instruction("HEALTH echo JSON only {\"ok\":true}")
        resp = await client.aio.models.generate_content(
            model=_hc_model,
            contents=prompts.gemini_user_placeholder(),
            config=genai_types.GenerateContentConfig(
                system_instruction=sys_inst,
                max_output_tokens=16,
            ),
        )
        _record_gemini_usage(_hc_model, resp)
        set_gemini_stack_degraded(False)
        if _gemini_failover_until > 0:
            _gemini_failover_until = 0.0
            logger.info("check_primary_health: Gemini OK — failover cleared, switching back to primary.")
        global _brain_openrouter_failover_until
        if _brain_openrouter_failover_until > 0:
            _brain_openrouter_failover_until = 0.0
            logger.info("check_primary_health: Brain OpenRouter cooldown cleared — will try Gemini next cycle.")
        return True
    except Exception as exc:
        logger.debug("check_primary_health: Gemini test failed: %s", exc)
        if getattr(config, "OPENROUTER_API_KEY", ""):
            set_gemini_stack_degraded(True)
            logger.info(
                "check_primary_health: Gemini still down — keeping OpenRouter-primary Eye/Brain until next OK probe."
            )
        return False


def get_failover_counts() -> tuple[int, int]:
    """Return (eye_failover_count, brain_failover_count) for resilience dashboard."""
    return (_eye_failover_count, _brain_failover_count)


def get_api_health() -> dict:
    """
    Return a snapshot of both API connection statuses for the /health endpoint.
    Reads class-level counters updated by every _call_gemini / _call_claude call.
    """
    _now = time.monotonic()

    def _secs_ago(ts: float) -> Optional[float]:
        return round(_now - ts, 1) if ts > 0.0 else None

    gemini_ok = config.GOOGLE_API_KEY != ""

    if not gemini_ok:
        gemini_status = "NO_KEY"
    elif BaseAgent._gemini_last_error:
        gemini_status = "ERROR"
    elif BaseAgent._gemini_last_success > 0:
        gemini_status = "OK"
    else:
        gemini_status = "UNKNOWN"

    groq_ok = bool(getattr(config, "GROQ_API_KEY", ""))
    groq_status = "OK" if groq_ok else "NO_KEY"

    openrouter_key = getattr(config, "OPENROUTER_API_KEY", "") or ""
    openrouter_has_key = bool(openrouter_key)
    if not openrouter_has_key:
        openrouter_status = "NO_KEY"
        openrouter_key_verified = False
    elif _openrouter_last_error:
        openrouter_status = "ERROR"
        openrouter_key_verified = True  # key present but last call failed
    elif _openrouter_last_success > 0:
        openrouter_status = "OK"
        openrouter_key_verified = True
    else:
        openrouter_status = "UNKNOWN"
        openrouter_key_verified = openrouter_has_key
    brain_failover_until_secs = round(_brain_openrouter_failover_until - _now, 0) if _brain_openrouter_failover_until > _now else 0

    failover = _is_failover_active()
    backup_cap = getattr(config, "BACKUP_MODEL_DAILY_BUDGET_CENTS", 100)
    backup_ok = BaseAgent._backup_budget_ok()

    return {
        "failover": {
            "active":          failover,
            "until_secs":      round(_gemini_failover_until - time.monotonic(), 0) if failover else 0,
            "backup_budget_ok": backup_ok,
            "backup_daily_cap_cents": backup_cap,
            "gemini_stack_degraded": is_gemini_stack_degraded(),
        },
        "groq": {
            "status":       groq_status,
            "model":        getattr(config, "GROQ_MODEL", "llama-3.1-8b-instant"),
            "edge_threshold_pct": round(getattr(config, "GROQ_EDGE_THRESHOLD", 0.12) * 100),
        },
        "siliconflow": {
            "status": "OK" if bool(getattr(config, "SILICONFLOW_API_KEY", "")) else "NO_KEY",
            "model":  getattr(config, "SILICONFLOW_MODEL", "deepseek-ai/DeepSeek-V3"),
            "role":   "tertiary_eye",
        },
        "openrouter": {
            "status":             openrouter_status,
            "key_verified":       openrouter_key_verified,
            "model":              OPENROUTER_AUTO_MODEL,
            "brain_failover_until_secs": brain_failover_until_secs,
            "last_success_ago":   _secs_ago(_openrouter_last_success),
            "last_error":         _openrouter_last_error,
        },
        "eden_ai": {
            "status":   "OK" if bool(getattr(config, "EDEN_AI_API_KEY", "")) else "NO_KEY",
            "providers": getattr(config, "EDEN_AI_PROVIDERS", "google,anthropic,openai"),
            "role":     "tertiary_brain_altcoin_primary",
        },
        "gemini": {
            "status":             gemini_status,
            "model_eye":          getattr(config, "GEMINI_EYE_MODEL", ""),
            "model_sniper":       getattr(config, "GEMINI_SNIPER_MODEL", "gemini-2.5-flash-lite"),
            "model_brain":        getattr(config, "GEMINI_BRAIN_MODEL", config.GEMINI_FLASH_LITE_MODEL),
            "model_emergency":    getattr(config, "GEMINI_EMERGENCY_MODEL", ""),
            "model_pro":          config.GEMINI_PRO_MODEL,
            "only_mode":          config.GEMINI_ONLY_MODE,
            "last_success_ago":   _secs_ago(BaseAgent._gemini_last_success),
            "last_error":         BaseAgent._gemini_last_error,
        },
    }


# ─── Base agent ───────────────────────────────────────────────────────────────

# Crypto ticker prefixes whose markets involve a specific price strike level.
_CRYPTO_PRICE_PREFIXES = (
    "KXBTCD", "KXETHD", "KXSOLD", "KXBTC-", "KXETH-", "KXSOL-",
    "KXBTCMAX", "KXBTCMIN", "KXETHMAXMON", "KXSOLMAX", "KXSOLMIN",
    "KXXRP", "KXDOGE",
)


def _is_crypto_price_market(ticker: str) -> bool:
    """True if this is a crypto price-level market (strike-based binary option)."""
    t = (ticker or "").upper()
    return any(t.startswith(p) or p in t for p in _CRYPTO_PRICE_PREFIXES)


async def _build_crypto_context(ticker: str) -> str:
    """Return a rich context string with current price, strike, and distance for AI prompts."""
    t = ticker.upper()
    symbol = None
    for s in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
        if s in t:
            symbol = s
            break
    if not symbol:
        return ""

    current_price = await get_crypto_price(symbol)

    # Parse strike from ticker: handles both "T2819.99" (>strike) and "B70000" (below) prefixes
    strike: Optional[float] = None
    parts = t.split("-")
    for p in reversed(parts):
        # Strip leading direction prefix (T = top/above, B = bottom/below) and trailing junk
        p_clean = p.strip().lstrip("TB").rstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")
        try:
            val = float(p_clean.replace("_", ""))
            if val >= 100:
                strike = val
                break
        except ValueError:
            pass

    # Adjust strike for markets that store price in cents (MAXMON/MINMON tickers use 100x)
    _CENTS_SCALE_PREFIXES = ("KXBTCMAX", "KXBTCMIN", "KXETHMAX", "KXETHMIN", "KXSOLMAX", "KXSOLMIN",
                             "KXBTCMAXMON", "KXBTCMINMON", "KXETHMAXMON", "KXETHMINMON")
    if strike and any(t.startswith(p) for p in _CENTS_SCALE_PREFIXES) and strike > 1_000_000:
        strike = strike / 100.0  # e.g. 7500000 → $75,000

    lines = []
    if current_price:
        lines.append(f"Current {symbol} price: ${current_price:,.2f}")
    if strike:
        lines.append(f"Market strike: ${strike:,.2f}")
    if current_price and strike:
        dist_pct = (strike - current_price) / current_price * 100
        direction = "ABOVE" if dist_pct > 0 else "BELOW"
        lines.append(
            f"Strike is {abs(dist_pct):.1f}% {direction} current price"
        )
        # Rough log-normal probability estimate (annualised vol ~85% for crypto)
        if strike > 0 and current_price > 0:
            # Kalshi ticker date format: YYMONDD (e.g. "26MAR20" = 2026-Mar-20)
            # Regex: first 2 digits = year (YY), month name, last 2 digits = day (DD)
            days = 7  # default
            import re as _re
            dm = _re.search(r"(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2})", t)
            if dm:
                try:
                    _months = {"JAN":1,"FEB":2,"MAR":3,"APR":4,"MAY":5,"JUN":6,
                               "JUL":7,"AUG":8,"SEP":9,"OCT":10,"NOV":11,"DEC":12}
                    # Kalshi format: YY + MON + DD (+ optional HH for time)
                    # group(1) = YY (26 → 2026), group(2) = MON, group(3) = DD
                    exp_year  = 2000 + int(dm.group(1))
                    exp_month = _months[dm.group(2)]
                    exp_day   = int(dm.group(3))
                    from datetime import date
                    expiry = date(exp_year, exp_month, exp_day)
                    days = max(1, (expiry - date.today()).days)
                except Exception:
                    pass
            sigma_annual = float(config.CRYPTO_GBM_SIGMA_ANNUAL)
            sigma_t = sigma_annual * math.sqrt(days / 365)
            if sigma_t > 0:
                d = math.log(current_price / strike) / sigma_t
                from math import erf, sqrt
                norm_cdf = lambda x: 0.5 * (1 + erf(x / sqrt(2)))
                # P(price > strike at expiry) under geometric Brownian motion
                p_above = norm_cdf(d)
                lines.append(
                    f"Statistical model (log-normal, {days}d to expiry): "
                    f"P(price > strike) ≈ {p_above:.1%}"
                )
    return "\n".join(lines) if lines else ""


class BaseAgent:
    name: str = "base"
    _claude_client: Optional[anthropic.AsyncAnthropic] = None
    _gemini_client: Optional[genai.Client] = None

    # ── Context cache: avoid rebuilding the same system prompt 3× per market ──
    # Key = market.ticker; value = (prompt_str, monotonic_timestamp).
    # Shared across all agent instances (class variable).
    _system_prompt_cache: dict[str, tuple[str, float]] = {}
    _PROMPT_CACHE_TTL: float = 120.0  # 2-minute TTL per market

    # ── API health tracking (class-level, shared) ─────────────────────────────
    _gemini_last_success: float = 0.0   # time.monotonic() of last OK call
    _gemini_last_error: Optional[str] = None
    _claude_last_success: float = 0.0
    _claude_last_error: Optional[str] = None

    @classmethod
    def _get_claude_client(cls) -> anthropic.AsyncAnthropic:
        if cls._claude_client is None:
            cls._claude_client = anthropic.AsyncAnthropic(
                api_key=config.ANTHROPIC_API_KEY,
                http_client=_shared_ai_httpx_client(),
            )
        return cls._claude_client

    @classmethod
    def _get_gemini_client(cls) -> genai.Client:
        if cls._gemini_client is None:
            cls._gemini_client = genai.Client(api_key=config.GOOGLE_API_KEY)
        return cls._gemini_client

    @staticmethod
    def _parse_compact_brain_json(text: str) -> Optional[dict[str, Any]]:
        """
        Extract the first {...} block and parse compact Brain JSON.
        Required keys: conviction_score (float 0..1), logic (string).
        """
        if not text:
            return None
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if not m:
            return None
        try:
            data = json.loads(m.group())
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        if "conviction_score" not in data or "logic" not in data:
            return None

        try:
            cs_raw = data.get("conviction_score")
            cs = float(cs_raw)
        except Exception:
            return None
        cs = max(0.0, min(1.0, cs))

        logic_raw = data.get("logic")
        if not isinstance(logic_raw, str):
            logic_raw = str(logic_raw) if logic_raw is not None else ""

        # Sanitize: prevent tags/control characters from being stored/used later.
        logic = (
            logic_raw.replace("\r", " ")
            .replace("\n", " ")
            .replace("<", "")
            .replace(">", "")
            .strip()
        )
        logic = logic[:240]

        try:
            parsed = _BrainDecisionOutput.model_validate({"conviction_score": cs, "logic": logic})
            return parsed.model_dump()
        except ValidationError:
            return None

    async def _call_llm(self, system_prompt: str, user_prompt: str, use_pro: bool = False) -> str:
        """
        Route to the configured primary LLM with automatic fallback.

        v4.9: OpenRouter Trinity primary (when key + OPENROUTER_TRINITY_PRIMARY) → Gemini API siphon on 402/429/5xx.
        Brain fallback → GEMINI_BRAIN_MODEL; emergency → GEMINI_EMERGENCY_MODEL; optional Claude.

        use_pro is ignored for Gemini (cost control — stay on Flash-Lite brain).
        """
        _ = use_pro  # retained for call-site compatibility
        primary = config.PRIMARY_LLM.lower()
        if primary not in ("gemini_flash", "gemini_pro", "claude"):
            primary = "gemini_flash"

        _brain_inference_source_var.set("GEMINI_CLOUD")
        if config.GEMINI_ONLY_MODE and primary == "claude":
            primary = "gemini_flash"

        if primary in ("gemini_flash", "gemini_pro"):
            global _brain_use_deepseek
            or_key = getattr(config, "OPENROUTER_API_KEY", "")
            trinity = getattr(config, "OPENROUTER_TRINITY_PRIMARY", True) and bool(or_key)

            if trinity:
                br_model = (
                    getattr(config, "OPENROUTER_OR_QUANT", "deepseek/deepseek-chat")
                    if _brain_use_deepseek
                    else (
                        _brain_trinity_model_var.get()
                        or select_openrouter_brain_model(None)
                    )
                )
                try:
                    text = await self._call_openrouter_trinity(
                        system_prompt, user_prompt, model=br_model
                    )
                    _brain_inference_source_var.set("OPENROUTER_CLOUD")
                    return text
                except OpenRouterSiphonError:
                    _schedule_openrouter_siphon_alert()
                    if is_gemini_stack_degraded() and or_key:
                        try:
                            text = await self._call_deepseek_backup(system_prompt, user_prompt)
                            _brain_inference_source_var.set("OPENROUTER_CLOUD")
                            return text
                        except Exception as exc_ds:
                            logger.warning(
                                "[%s] Degraded stack: DeepSeek httpx after OR siphon: %s",
                                self.name,
                                str(exc_ds)[:80],
                            )
                    logger.warning("[%s] OpenRouter trinity siphon → Gemini brain", self.name)
                except Exception as exc:
                    if is_gemini_stack_degraded() and or_key:
                        try:
                            text = await self._call_deepseek_backup(system_prompt, user_prompt)
                            _brain_inference_source_var.set("OPENROUTER_CLOUD")
                            return text
                        except Exception as exc_ds:
                            logger.warning(
                                "[%s] Degraded stack: DeepSeek httpx after OR fail: %s",
                                self.name,
                                str(exc_ds)[:80],
                            )
                    logger.warning(
                        "[%s] OpenRouter trinity failed (%s) → Gemini",
                        self.name,
                        str(exc)[:100],
                    )

            _brain_inference_source_var.set("GEMINI_CLOUD")
            # ── Failover: DeepSeek via httpx when not using full trinity OR path ─────
            if _brain_use_deepseek and or_key and not trinity:
                try:
                    return await self._call_deepseek_backup(system_prompt, user_prompt)
                except Exception as exc:
                    logger.warning("[%s] DeepSeek backup failed: %s", self.name, exc)
                    raise
            # ── Gemini: Brain → Emergency Flash (skipped while stack degraded + OR key) ─
            model_primary = getattr(config, "GEMINI_BRAIN_MODEL", config.GEMINI_FLASH_LITE_MODEL)
            model_em = getattr(config, "GEMINI_EMERGENCY_MODEL", "gemini-1.5-flash")
            if is_gemini_stack_degraded() and or_key:
                try:
                    text = await self._call_deepseek_backup(system_prompt, user_prompt)
                    _brain_inference_source_var.set("OPENROUTER_CLOUD")
                    return text
                except Exception as exc_ds:
                    logger.warning(
                        "[%s] Stack degraded: DeepSeek httpx failed: %s", self.name, str(exc_ds)[:80]
                    )
            if config.GOOGLE_API_KEY and not is_gemini_stack_degraded():
                try:
                    return await self._call_gemini(system_prompt, user_prompt, model=model_primary)
                except Exception as exc:
                    logger.warning(
                        "[%s] Brain primary Gemini failed (%s) — retry emergency %s.",
                        self.name,
                        str(exc)[:100],
                        model_em,
                    )
                    try:
                        return await self._call_gemini(system_prompt, user_prompt, model=model_em)
                    except Exception as exc2:
                        if config.AI_FALLBACK_ENABLED and config.ANTHROPIC_API_KEY and not config.GEMINI_ONLY_MODE:
                            logger.warning(
                                "[%s] Emergency Gemini failed (%s) — fallback to Claude.",
                                self.name,
                                str(exc2)[:100],
                            )
                            return await self._call_claude(system_prompt, user_prompt)
                        raise
            if config.ANTHROPIC_API_KEY and not config.GEMINI_ONLY_MODE:
                return await self._call_claude(system_prompt, user_prompt)
            raise ValueError("No AI API keys configured.")

        else:
            # ── Claude-first path (only when GEMINI_ONLY_MODE is False) ───────
            _brain_inference_source_var.set("GEMINI_CLOUD")
            if config.ANTHROPIC_API_KEY:
                try:
                    return await self._call_claude(system_prompt, user_prompt)
                except Exception as exc:
                    if config.AI_FALLBACK_ENABLED and config.GOOGLE_API_KEY:
                        logger.warning(
                            "[%s] Claude failed (%s) — fallback to Gemini Brain Lite.",
                            self.name, exc,
                        )
                        try:
                            return await self._call_gemini(
                                system_prompt,
                                user_prompt,
                                model=getattr(config, "GEMINI_BRAIN_MODEL", config.GEMINI_FLASH_LITE_MODEL),
                            )
                        except Exception:
                            return await self._call_gemini(
                                system_prompt, user_prompt, model=getattr(config, "GEMINI_EMERGENCY_MODEL", "gemini-1.5-flash")
                            )
                    raise
            if config.GOOGLE_API_KEY:
                try:
                    return await self._call_gemini(
                        system_prompt,
                        user_prompt,
                        model=getattr(config, "GEMINI_BRAIN_MODEL", config.GEMINI_FLASH_LITE_MODEL),
                    )
                except Exception:
                    return await self._call_gemini(
                        system_prompt, user_prompt, model=getattr(config, "GEMINI_EMERGENCY_MODEL", "gemini-1.5-flash")
                    )
            raise ValueError("No AI API keys configured.")

    async def _call_openrouter_trinity(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: str,
    ) -> str:
        """OpenRouter chat completion; raises OpenRouterSiphonError on 402/429/5xx."""
        if not getattr(config, "OPENROUTER_API_KEY", ""):
            raise ValueError("OPENROUTER_API_KEY missing")
        client = _get_openrouter_client()
        if not client:
            raise ValueError("OpenRouter client unavailable")
        parts = [p.strip() for p in (system_prompt, user_prompt) if p and str(p).strip()]
        system_one = prompts.system_instruction(" | ".join(parts))
        max_out = int(getattr(config, "GEMINI_BRAIN_MAX_OUTPUT_TOKENS", 256))
        try:
            r = await client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_one},
                    {"role": "user", "content": prompts.gemini_user_placeholder()},
                ],
                max_tokens=max_out,
                extra_body=_openrouter_completion_extra_body(),
            )
        except Exception as exc:
            if isinstance(APIStatusError, type) and isinstance(exc, APIStatusError):
                if _openrouter_triggers_siphon(exc):
                    raise OpenRouterSiphonError(str(exc)[:200]) from exc
            if _openrouter_triggers_siphon(exc):
                raise OpenRouterSiphonError(str(exc)[:200]) from exc
            raise
        _record_openrouter_from_completion(model, r)
        return (r.choices[0].message.content or "").strip()

    async def _call_claude(self, system_prompt: str, user_prompt: str) -> str:
        client = self._get_claude_client()
        parts = [p.strip() for p in (system_prompt, user_prompt) if p and str(p).strip()]
        sys_wrapped = prompts.system_instruction(" | ".join(parts))
        try:
            msg = await client.messages.create(
                model=config.CLAUDE_MODEL,
                max_tokens=config.CLAUDE_MAX_TOKENS,
                system=sys_wrapped,
                messages=[{"role": "user", "content": prompts.gemini_user_placeholder()}],
            )
            BaseAgent._claude_last_success = time.monotonic()
            BaseAgent._claude_last_error   = None
            return msg.content[0].text if msg.content else ""
        except Exception as exc:
            BaseAgent._claude_last_error = str(exc)[:120]
            raise

    @staticmethod
    def _is_gemini_quota_error(exc: Exception) -> bool:
        """True if exception is 429 / QuotaExceeded / RESOURCE_EXHAUSTED (triggers failover)."""
        s = (str(exc) or "").upper()
        return (
            "429" in s
            or "QUOTA" in s
            or "QUOTA_EXCEEDED" in s
            or "RESOURCE_EXHAUSTED" in s
            or "RATE_LIMIT" in s
        )

    async def _call_gemini(
        self,
        system_prompt: str,
        user_prompt: str,
        model: Optional[str] = None,
        *,
        max_output_tokens: Optional[int] = None,
    ) -> str:
        client = self._get_gemini_client()
        _model = model or getattr(config, "GEMINI_BRAIN_MODEL", config.GEMINI_FLASH_LITE_MODEL)
        parts = [p.strip() for p in (system_prompt, user_prompt) if p and str(p).strip()]
        sys_wrapped = prompts.system_instruction(" | ".join(parts))
        max_out = max_output_tokens
        if max_out is None:
            max_out = int(getattr(config, "GEMINI_BRAIN_MAX_OUTPUT_TOKENS", 256))

        _gen_cfg = genai_types.GenerateContentConfig(
            system_instruction=sys_wrapped,
            max_output_tokens=max_out,
        )

        try:
            response = await client.aio.models.generate_content(
                model=_model,
                contents=prompts.gemini_user_placeholder(),
                config=_gen_cfg,
            )
            BaseAgent._gemini_last_success = time.monotonic()
            BaseAgent._gemini_last_error   = None
            global _gemini_calls_since_report
            _gemini_calls_since_report += 1
            _record_gemini_usage(_model, response)
            return (getattr(response, "text", None) or "").strip()
        except Exception as exc:
            BaseAgent._gemini_last_error = str(exc)[:120]
            if BaseAgent._is_gemini_quota_error(exc):
                global _gemini_failover_until
                dur = getattr(config, "FAILOVER_DURATION_SECONDS", 14400)
                _gemini_failover_until = time.monotonic() + dur
                if getattr(config, "OPENROUTER_API_KEY", ""):
                    set_gemini_stack_degraded(True)
                logger.warning(
                    "Gemini quota/429 detected — failover to DeepSeek for %.1fh. Error: %s",
                    dur / 3600.0, str(exc)[:80],
                )
            raise

    @classmethod
    def _backup_budget_ok(cls) -> bool:
        """True if we're under daily backup spend cap. Resets at midnight UTC."""
        global _backup_spend_cents_today, _backup_spend_date_utc
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if _backup_spend_date_utc != today:
            _backup_spend_cents_today = 0.0
            _backup_spend_date_utc = today
        cap = getattr(config, "BACKUP_MODEL_DAILY_BUDGET_CENTS", 100)
        return _backup_spend_cents_today < cap

    @classmethod
    async def _call_deepseek_backup(cls, system_prompt: str, user_prompt: str) -> str:
        """Call DeepSeek via OpenRouter as Brain backup. Tracks daily spend; raises if over budget."""
        if not getattr(config, "OPENROUTER_API_KEY", ""):
            raise ValueError("OPENROUTER_API_KEY not set — cannot use backup model")
        if not cls._backup_budget_ok():
            raise ValueError("Backup model daily budget ($1) exceeded")
        model = getattr(config, "DEEPSEEK_FAILOVER_MODEL", "deepseek/deepseek-chat")
        parts = [p.strip() for p in (system_prompt, user_prompt) if p and str(p).strip()]
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": prompts.system_instruction(" | ".join(parts))},
                {"role": "user", "content": prompts.gemini_user_placeholder()},
            ],
            "max_tokens": 512,
        }
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(
                float(config.HTTP_TIMEOUT_SECONDS),
                connect=float(config.HTTP_CONNECT_TIMEOUT_SECONDS),
            ),
            trust_env=False,
        ) as client:
            r = await client.post(
                OPENROUTER_URL,
                json=payload,
                headers={
                    "Authorization": f"Bearer {config.OPENROUTER_API_KEY}",
                    "Content-Type": "application/json",
                },
            )
            r.raise_for_status()
            data = r.json()
        text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        # Track spend: use usage if present, else estimate
        global _backup_spend_cents_today, _backup_spend_date_utc
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if _backup_spend_date_utc != today:
            _backup_spend_cents_today = 0.0
            _backup_spend_date_utc = today
        usage = data.get("usage", {})
        inp = usage.get("prompt_tokens") or 0
        out = usage.get("completion_tokens") or 0
        if inp or out:
            # DeepSeek V3.2 ~$0.26/M in, $0.38/M out
            cost_cents = (inp * 0.26 / 1_000_000 + out * 0.38 / 1_000_000) * 100
        else:
            cost_cents = BACKUP_ESTIMATE_CENTS_PER_CALL
        _backup_spend_cents_today += cost_cents
        if _spend_tracker is not None:
            _spend_tracker.add_openrouter_usd(cost_cents / 100.0)
        return text

    @staticmethod
    def _extract_float(text: str, default: float = 0.5) -> float:
        matches = re.findall(r"\b(0\.\d+|1\.0+|0|1)\b", text)
        for m in matches:
            val = float(m)
            if 0.0 <= val <= 1.0:
                return val
        return default

    async def _get_base_system_prompt(self, market: Market) -> str:
        # Context cache: the same ticker's prompt is reused within 2 minutes.
        # Saves 2 redundant builds per market evaluation (3 LLM agents share one prompt).
        _now = time.monotonic()
        _cached = BaseAgent._system_prompt_cache.get(market.ticker)
        if _cached is not None and (_now - _cached[1]) < BaseAgent._PROMPT_CACHE_TTL:
            return _cached[0]

        ticker_upper = market.ticker.upper()
        is_crypto = any(prefix in ticker_upper for prefix in ["BTC", "ETH", "SOL", "XRP", "DOGE"])

        if is_crypto:
            crypto_ctx = await _build_crypto_context(market.ticker)
            if crypto_ctx:
                live = " ".join((crypto_ctx or "").split())
                domain_instruction = (
                    f"Crypto LIVE_primary baseline max15pct_dev_without_justification {live}"
                )
            else:
                domain_instruction = "Crypto momentum vol S_R DTE baseline"
        else:
            domain_instruction = "Forecast base_rates fundamentals calibrated_prob"

        body = (
            f"{domain_instruction} ticker={market.ticker} title={market.title!r} "
            f"subtitle={market.subtitle!r} "
            'schema={"probability":0-1,"confidence":0-1,"reasoning":"<short>"}'
        )
        BaseAgent._system_prompt_cache[market.ticker] = (body, _now)
        return body

    async def evaluate(self, market: Market, orderbook: Optional[OrderBook] = None, mode: str = "normal") -> AgentResult:
        if mode == "quick":
            mid_price = (market.yes_bid + market.yes_ask) / 2
            crypto_ctx = await _build_crypto_context(market.ticker)
            ctx_line = " ".join((crypto_ctx or "").split())
            system = (
                f"SCALP 15m_momentum_vs_mid {ctx_line} "
                'schema={"probability":0-1,"confidence":0-1,"reasoning":"<short>"}'
            ).strip()
            prompt = (
                f"ticker={market.ticker} bid={market.yes_bid} ask={market.yes_ask} mid={mid_price:.1f}c"
            )
        else:
            system = await self._get_base_system_prompt(market)
            prompt = (
                f"ticker={market.ticker} title={market.title!r} yes_bid={market.yes_bid} yes_ask={market.yes_ask} "
                "init_est_ignore_mkt_then_compare_edge"
            )

        try:
            # Brain path: OpenRouter Trinity or GEMINI_BRAIN_MODEL (use_pro ignored for cost).
            text = await self._call_llm(system, prompt, use_pro=(mode == "normal"))
            src = _brain_inference_source_var.get()
            # Optional compact schema: {conviction_score, logic}
            compact = self._parse_compact_brain_json(text)
            if compact is not None:
                cs = float(compact["conviction_score"])
                logic = str(compact["logic"])
                # Map conviction_score into the existing scoring pipeline:
                # treat it as a probability-like signal and also as confidence weight.
                return AgentResult(self.name, cs, cs, logic, text, inference_source=src)

            # Legacy schema: {probability, confidence, reasoning}
            match = re.search(r"\{.*\}", text, re.DOTALL)
            if match:
                data = json.loads(match.group())
                return AgentResult(
                    self.name,
                    float(data.get("probability", 0.5)),
                    float(data.get("confidence", 0.5)),
                    str(data.get("reasoning", "")),
                    text,
                    inference_source=src,
                )
            return AgentResult(
                self.name,
                self._extract_float(text),
                0.5,
                "fallback",
                text,
                inference_source=src,
            )
        except Exception as exc:
            # Ensure inference_source is captured even when parsing fails.
            src = _brain_inference_source_var.get()
            return AgentResult(self.name, 0.5, 0.0, f"error: {exc}", str(exc), inference_source=src)


# ─── Agents ───────────────────────────────────────────────────────────────────

class ForecastingAgent(BaseAgent):
    name = "forecasting"
    async def analyze(self, market: Market, orderbook: Optional[OrderBook] = None) -> AgentResult:
        prompt = (
            f"title={market.title!r} ticker={market.ticker} yes_bid={market.yes_bid} yes_ask={market.yes_ask} "
            "base_rates fundamentals opportunity_cost"
        )
        try:
            system = await self._get_base_system_prompt(market)
            text = await self._call_llm(system, prompt, use_pro=True)
            match = re.search(r"\{.*\}", text, re.DOTALL)
            if match:
                data = json.loads(match.group())
                return AgentResult(self.name, float(data.get("probability", 0.5)), float(data.get("confidence", 0.5)), str(data.get("reasoning", "")), text)
            prob = self._extract_float(text)
            return AgentResult(self.name, prob, 0.5, "fallback", text)
        except Exception as exc:
            return AgentResult(self.name, 0.5, 0.0, f"error: {exc}", str(exc))


class SentimentAgent(BaseAgent):
    name = "sentiment"
    async def analyze(self, market: Market, orderbook: Optional[OrderBook] = None) -> AgentResult:
        prompt = (
            f"title={market.title!r} ticker={market.ticker} yes_bid={market.yes_bid} yes_ask={market.yes_ask} "
            "news_sentiment opinion momentum"
        )
        try:
            system = await self._get_base_system_prompt(market)
            text = await self._call_llm(system, prompt, use_pro=True)
            match = re.search(r"\{.*\}", text, re.DOTALL)
            if match:
                data = json.loads(match.group())
                return AgentResult(self.name, float(data.get("probability", 0.5)), float(data.get("confidence", 0.5)), str(data.get("reasoning", "")), text)
            return AgentResult(self.name, self._extract_float(text), 0.5, "fallback", text)
        except Exception as exc:
            return AgentResult(self.name, 0.5, 0.0, f"error: {exc}", str(exc))


class RiskAgent(BaseAgent):
    """Quantitative risk assessment — does NOT echo market price.
    Evaluates: spread quality, liquidity, distance from 50%, and days-to-expiry risk.
    Returns a probability that reflects the RISKINESS of the trade, not the market price.
    """
    name = "risk"

    async def analyze(self, market: Market, orderbook: Optional[OrderBook] = None) -> AgentResult:
        bid = market.yes_bid
        ask = market.yes_ask
        mid = market.mid_price
        spread = ask - bid

        # Spread quality: tight spread = liquid = higher confidence in mid as fair value
        spread_penalty = min(0.15, spread / 100.0)

        # Distance from 50% = how "binary" the market is
        # Markets near 5¢ or 95¢ = very skewed, high risk of being wrong
        dist_from_50 = abs(mid - 50) / 50.0  # 0 = at 50¢, 1 = at 0¢ or 100¢

        # Orderbook imbalance signal (if available)
        ob_signal = 0.0
        if orderbook:
            try:
                total_yes = sum(l.quantity for l in (orderbook.yes or []))
                total_no  = sum(l.quantity for l in (orderbook.no or []))
                total = total_yes + total_no
                if total > 0:
                    # >60% yes orders = bullish pressure
                    ob_signal = (total_yes / total - 0.5) * 0.2
            except Exception:
                pass

        # Base probability: market mid adjusted by orderbook pressure
        base_prob = mid / 100.0
        adjusted_prob = max(0.01, min(0.99, base_prob + ob_signal))

        # Confidence: lower when spread is wide or market is at extreme prices
        confidence = max(0.3, 0.9 - spread_penalty - dist_from_50 * 0.3)

        reasoning = (
            f"spread={spread}¢ dist_from_50={dist_from_50:.2f} "
            f"ob_signal={ob_signal:+.3f} adj_prob={adjusted_prob:.3f}"
        )
        return AgentResult(self.name, adjusted_prob, confidence, reasoning, "quantitative")


class ArbitrageAgent(BaseAgent):
    """Spread and liquidity analysis — checks if this market is efficiently priced.
    Uses orderbook depth and bid-ask spread to assess pricing quality.
    """
    name = "arbitrage"

    async def analyze(self, market: Market, orderbook: Optional[OrderBook] = None) -> AgentResult:
        bid = market.yes_bid
        ask = market.yes_ask
        mid = market.mid_price

        # YES + NO ask should sum to ~100¢ in an efficient market
        # yes_ask + (100 - yes_bid) = total cost to hold both sides
        implied_sum = ask + (100 - bid)
        # < 100 = potential arb, > 100 = market maker premium (spread cost)
        efficiency = 100 / max(1, implied_sum)  # 1.0 = perfectly efficient

        # Liquidity score from open interest
        oi = getattr(market, 'volume', 0) or 0
        liq_score = min(1.0, oi / 5000.0)

        # Final probability: efficiency-weighted mid
        # If market is efficient (efficiency ≈ 1), trust mid. If not, be skeptical.
        base_prob = mid / 100.0

        # Orderbook depth signal
        depth_signal = 0.0
        if orderbook:
            try:
                yes_depth = sum(l.price * l.quantity for l in (orderbook.yes or []))
                no_depth  = sum(l.price * l.quantity for l in (orderbook.no or []))
                total_depth = yes_depth + no_depth
                if total_depth > 0:
                    depth_signal = (yes_depth / total_depth - 0.5) * 0.15
            except Exception:
                pass

        adjusted_prob = max(0.01, min(0.99, base_prob + depth_signal))
        confidence = max(0.3, min(0.85, efficiency * 0.7 + liq_score * 0.3))

        reasoning = (
            f"implied_sum={implied_sum}¢ efficiency={efficiency:.3f} "
            f"depth_signal={depth_signal:+.3f} adj={adjusted_prob:.3f}"
        )
        return AgentResult(self.name, adjusted_prob, confidence, reasoning, "quantitative")


class SecondaryAgent(BaseAgent):
    name = "secondary"
    async def analyze(self, market: Market, orderbook: Optional[OrderBook] = None) -> AgentResult:
        prompt = (
            f"title={market.title!r} ticker={market.ticker} ignore_mkt_price fundamentals base_rates"
        )
        try:
            system = await self._get_base_system_prompt(market)
            text = await self._call_llm(system, prompt, use_pro=True)
            match = re.search(r"\{.*\}", text, re.DOTALL)
            if match:
                data = json.loads(match.group())
                return AgentResult(self.name, float(data.get("probability", 0.5)), float(data.get("confidence", 0.5)), str(data.get("reasoning", "")), text)
            return AgentResult(self.name, self._extract_float(text), 0.5, "fallback", text)
        except Exception as exc:
            return AgentResult(self.name, 0.5, 0.0, f"error: {exc}", str(exc))


# ─── Claude Validator ─────────────────────────────────────────────────────────

class ClaudeValidator(BaseAgent):
    """
    Single high-conviction Claude call — used ONLY when Gemini pre-screens to
    >= GEMINI_PRESCREEN_THRESHOLD.  Acts as a strict 'second opinion' gate to
    avoid false positives, while preserving most Claude credits for genuinely
    ambiguous markets.

    Returns a float probability (0.0 = reject, > 0 = confidence level).
    Raises exceptions on auth errors (401/403) so ConsensusEngine can detect
    credit exhaustion and switch to GEMINI_ONLY_MODE.
    """
    name = "claude_validator"

    async def validate(
        self,
        market: Market,
        gemini_score: float,
        gemini_reasoning: dict[str, str],
    ) -> float:
        summary = next(iter(gemini_reasoning.values()), "")[:300]
        system = (
            'VALIDATOR skeptical schema {"confirm":bool,"probability":0-1,"reasoning":"<short>"}'
        )
        prompt = (
            f"ticker={market.ticker} title={market.title!r} yes_bid={market.yes_bid} yes_ask={market.yes_ask} "
            f"gemini_score={gemini_score:.4f} gemini_summary={summary!r}"
        )

        # Always calls Claude regardless of PRIMARY_LLM — this IS the Claude validation step.
        text = await self._call_claude(system, prompt)

        match = re.search(r"\{.*?\}", text, re.DOTALL)
        if match:
            try:
                data = json.loads(match.group())
                if not data.get("confirm", False):
                    return 0.0  # Explicit rejection
                return float(data.get("probability", 0.5))
            except (json.JSONDecodeError, ValueError):
                pass

        # Fallback: extract any probability float; treat ambiguity conservatively
        val = self._extract_float(text)
        return val if val > 0.5 else 0.0


# ─── Consensus Engine ─────────────────────────────────────────────────────────

class ConsensusEngine:
    """
    Two-phase evaluation engine (v4.9 OR-TRINITY + Gemini siphon):

    Phase 0 — Eye: OpenRouter Scout (OR_EYE) when trinity primary; siphon to Gemini 1.5 Flash 8B on 402/429/5xx;
               then Gemini Flash-Lite sniper / Groq / SiliconFlow.

    Phase 1 — Brain: OpenRouter Sniper (edge≥12%) or Quant (edge≥20%) via parallel agents; siphon to Gemini brain on OR errors.

    Phase 2 — Claude validator when GEMINI_ONLY_MODE is False and pre-screen passes threshold.
    """

    # Context cache: (ticker:agentname) → (system_prompt_str, monotonic_timestamp)
    # Avoids rebuilding identical prompts (which include live crypto prices) within a cycle.
    _prompt_cache: dict[str, tuple[str, float]] = {}
    _PROMPT_TTL: float = 300.0  # 5 minutes

    def __init__(self) -> None:
        self.agents: dict[str, Any] = {
            "forecasting": ForecastingAgent(),
            "sentiment":   SentimentAgent(),
            "risk":        RiskAgent(),
            "arbitrage":   ArbitrageAgent(),
            "secondary":   SecondaryAgent(),
        }
        self._claude_validator = ClaudeValidator()

    # ── Internal helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _weighted_score(results: dict[str, "AgentResult"]) -> float:
        weighted_sum = total_weight = 0.0
        for name, res in results.items():
            w = config.AGENT_WEIGHTS.get(name, 1.0) * res.confidence
            weighted_sum += res.probability * w
            total_weight  += w
        return weighted_sum / total_weight if total_weight > 0 else 0.5

    @staticmethod
    def _action_from_score(
        score: float, market: Market
    ) -> tuple[str, str, int]:
        """Return (action, side, price) derived from a consensus score."""
        thresh = config.CONVICTION_THRESHOLD
        if score >= thresh:
            return "buy_yes", "yes", market.yes_ask
        if (1.0 - score) >= thresh:
            return "buy_no", "no", 100 - market.yes_bid
        return "skip", "yes", market.yes_ask

    # ── Main evaluation ────────────────────────────────────────────────────────

    async def evaluate(
        self,
        market: Market,
        orderbook: Optional[OrderBook] = None,
        mode: str = "normal",
        groq_edge_threshold: Optional[float] = None,
    ) -> ConsensusResult:

        groq_edge: Optional[float] = None  # set when Phase 0 passes (for failover logic)
        brain_inference_source: str = "GEMINI_CLOUD"
        _judgment_size_mult: float = 1.0

        # ── Phase 0 : Eye Scanner (OR Trinity / Gemini / sniper / Groq / SiliconFlow) ─
        # Run every 30s; if edge < threshold → terminate early (no Gemini call).
        # Tier 1 Hourly uses 10%; default 12%. Same threshold for both backends.
        if (
            getattr(config, "GOOGLE_API_KEY", "")
            or config.GROQ_API_KEY
        ) and (getattr(config, "GROQ_EDGE_THRESHOLD", 0.12) > 0 or (groq_edge_threshold or 0) > 0):
            eye_result = await scan_mathematical_edge(market)
            if eye_result is not None:
                _judgment_size_mult = float(eye_result.judgment_size_multiplier)
                edge, prob_yes = eye_result.edge, eye_result.prob_yes
                threshold = groq_edge_threshold if groq_edge_threshold is not None else getattr(config, "GROQ_EDGE_THRESHOLD", 0.12)
                if edge < threshold:
                    logger.info(
                        "  [EYE PRESCREENED] %s — edge=%.1f%% < %.0f%% → skip (Gemini call saved)",
                        market.ticker, edge * 100, threshold * 100,
                    )
                    implied = market.yes_ask / 100.0
                    side = "yes" if prob_yes > implied else "no"
                    price = market.yes_ask if side == "yes" else (100 - market.yes_bid)
                    return ConsensusResult(
                        ticker=market.ticker,
                        action="skip",
                        consensus_score=prob_yes,
                        agent_scores={"eye_scanner": prob_yes},
                        agent_reasoning={
                            "eye_scanner": f"Math edge={edge:.1%} < {threshold:.0%} threshold",
                        },
                        recommended_side=side,
                        recommended_price=price,
                        decision_tag="[EYE PRESCREENED]",
                        validator="eye",
                        gemini_score=None,
                        claude_score=None,
                        judgment_size_multiplier=_judgment_size_mult,
                    )
                groq_edge = edge
                _brain_lbl = (
                    "OpenRouter Trinity"
                    if getattr(config, "OPENROUTER_TRINITY_PRIMARY", True)
                    and getattr(config, "OPENROUTER_API_KEY", "")
                    else "Gemini"
                )
                logger.info(
                    "  [EYE PASS] %s — edge=%.1f%% >= %.0f%% → escalating to Brain (%s)",
                    market.ticker,
                    edge * 100,
                    threshold * 100,
                    _brain_lbl,
                )

        # ── Failover: use DeepSeek only when Groq edge > 15% and backup budget OK ─
        # When OpenRouter is covering a Gemini outage, do not skip low-edge markets here.
        failover_min_edge = getattr(config, "FAILOVER_GROQ_EDGE_MIN", 0.15)
        _or_covers_gemini = is_gemini_stack_degraded() and bool(getattr(config, "OPENROUTER_API_KEY", ""))
        if _is_failover_active() and not _or_covers_gemini:
            if groq_edge is None or groq_edge <= failover_min_edge:
                logger.info(
                    "  [FAILOVER SKIP] %s — Eye edge %.1f%% <= %.0f%% (DeepSeek only for edge > 15%%)",
                    market.ticker, (groq_edge or 0) * 100, failover_min_edge * 100,
                )
                return ConsensusResult(
                    ticker=market.ticker, action="skip",
                    consensus_score=0.5,
                    agent_scores={"failover": 0.5}, agent_reasoning={"failover": "Gemini failover; edge not >15%"},
                    recommended_side="yes", recommended_price=market.yes_ask,
                    decision_tag="[FAILOVER SKIP]", validator="gemini",
                    gemini_score=None, claude_score=None,
                    judgment_size_multiplier=_judgment_size_mult,
                )
            if not BaseAgent._backup_budget_ok():
                logger.info("  [FAILOVER SKIP] %s — backup daily budget ($1) exceeded", market.ticker)
                return ConsensusResult(
                    ticker=market.ticker, action="skip",
                    consensus_score=0.5,
                    agent_scores={"failover": 0.5}, agent_reasoning={"failover": "Backup budget exceeded"},
                    recommended_side="yes", recommended_price=market.yes_ask,
                    decision_tag="[FAILOVER SKIP]", validator="gemini",
                    gemini_score=None, claude_score=None,
                    judgment_size_multiplier=_judgment_size_mult,
                )

        # ── Phase 1 : Gemini pre-screen (all 5 agents in parallel) — "The Brain" ─
        # Recovery: after 429/503 we use OpenRouter for 30s cooldown, then try Gemini again (or when health check passes).
        global _brain_use_deepseek, _brain_openrouter_failover_until, _brain_failover_count
        use_openrouter_first = time.monotonic() < _brain_openrouter_failover_until
        if use_openrouter_first and getattr(config, "OPENROUTER_API_KEY", "") and (groq_edge or 0) > failover_min_edge:
            _brain_failover_count += 1
            logger.info(
                "[SENTRY] Primary Brain (Gemini) in cooldown. Using OpenRouter Failover for this cycle."
            )
            brain_inference_source = "GEMINI_CLOUD"
            failover_result = await openrouter_brain_validate((market, orderbook))
            if failover_result is not None:
                gemini_score, agent_scores, agent_reasoning = failover_result
                action, side, price = self._action_from_score(gemini_score, market)
            else:
                # Tertiary: try Eden AI before skipping
                if getattr(config, "EDEN_AI_API_KEY", "") and (groq_edge or 0) > failover_min_edge:
                    logger.info("[SENTRY] OpenRouter failed. Trying Eden AI tertiary failover.")
                    failover_result = await eden_ai_brain_validate((market, orderbook))
                    if failover_result is not None:
                        gemini_score, agent_scores, agent_reasoning = failover_result
                        action, side, price = self._action_from_score(gemini_score, market)
                    else:
                        return ConsensusResult(
                            ticker=market.ticker, action="skip",
                            consensus_score=0.5,
                            agent_scores={"openrouter_failover": 0.5},
                            agent_reasoning={"openrouter_failover": "OpenRouter + Eden AI failed"},
                            recommended_side="yes", recommended_price=market.yes_ask,
                            decision_tag="[OPENROUTER + EDEN FAILED]", validator="gemini",
                            inference_source="GEMINI_CLOUD",
                            gemini_score=None, claude_score=None,
                            judgment_size_multiplier=_judgment_size_mult,
                        )
                else:
                    return ConsensusResult(
                        ticker=market.ticker, action="skip",
                        consensus_score=0.5,
                        agent_scores={"openrouter_failover": 0.5},
                        agent_reasoning={"openrouter_failover": "OpenRouter call failed"},
                        recommended_side="yes", recommended_price=market.yes_ask,
                        decision_tag="[OPENROUTER FALLBACK FAILED]", validator="gemini",
                        inference_source="GEMINI_CLOUD",
                        gemini_score=None, claude_score=None,
                        judgment_size_multiplier=_judgment_size_mult,
                    )
        else:
            # Multi-Asset: Eden AI primary for Altcoin (KXETH/KXSOL/KXXRP) — multi-provider consensus
            _use_eden_altcoin = (
                _is_altcoin_market(market.ticker)
                and getattr(config, "EDEN_AI_API_KEY", "")
                and (groq_edge or 0) > failover_min_edge
            )
            if _use_eden_altcoin:
                eden_result = await eden_ai_brain_validate((market, orderbook))
                if eden_result is not None:
                    gemini_score, agent_scores, agent_reasoning = eden_result
                    action, side, price = self._action_from_score(gemini_score, market)
                    logger.info(
                        "  [EDEN AI ALTCOIN] %s — multi-provider consensus score=%.3f",
                        market.ticker, gemini_score,
                    )
                    brain_inference_source = "GEMINI_CLOUD"
                else:
                    _use_eden_altcoin = False  # fall through to Gemini
            if not _use_eden_altcoin:
                try:
                    if _is_failover_active() and (groq_edge or 0) > failover_min_edge:
                        _brain_use_deepseek = True
                    llm_names    = ["forecasting", "sentiment", "secondary"]
                    static_names = ["risk", "arbitrage"]

                    _tr_tok = _brain_trinity_model_var.set(select_openrouter_brain_model(groq_edge))
                    try:
                        llm_results, static_results = await asyncio.gather(
                            asyncio.gather(
                                *[self.agents[n].evaluate(market, orderbook, mode=mode) for n in llm_names]
                            ),
                            asyncio.gather(
                                *[self.agents[n].analyze(market, orderbook) for n in static_names]
                            ),
                        )
                    finally:
                        _brain_trinity_model_var.reset(_tr_tok)

                    results: dict[str, Any] = {}
                    for name, res in zip(llm_names,    llm_results):    results[name] = res
                    for name, res in zip(static_names, static_results): results[name] = res

                    brain_inference_source = (
                        "OPENROUTER_CLOUD"
                        if getattr(config, "OPENROUTER_TRINITY_PRIMARY", True)
                        and getattr(config, "OPENROUTER_API_KEY", "")
                        else "GEMINI_CLOUD"
                    )

                    gemini_score = self._weighted_score(results)
                    action, side, price = self._action_from_score(gemini_score, market)

                    agent_scores   = {n: r.probability for n, r in results.items()}
                    agent_reasoning = {n: r.reasoning  for n, r in results.items()}
                except Exception as exc:
                    if (
                        _is_gemini_brain_exhausted(exc)
                        and (groq_edge or 0) > failover_min_edge
                        and getattr(config, "OPENROUTER_API_KEY", "")
                    ):
                        _brain_failover_count += 1
                        logger.warning(
                            "[SENTRY] Primary Brain (Gemini) exhausted. Switching to OpenRouter Failover."
                        )
                        _brain_openrouter_failover_until = time.monotonic() + BRAIN_OPENROUTER_COOLDOWN_SECONDS
                        failover_result = await openrouter_brain_validate((market, orderbook))
                        if failover_result is not None:
                            gemini_score, agent_scores, agent_reasoning = failover_result
                            action, side, price = self._action_from_score(gemini_score, market)
                        else:
                            # Tertiary: Eden AI before skipping
                            if getattr(config, "EDEN_AI_API_KEY", "") and (groq_edge or 0) > failover_min_edge:
                                logger.info("[SENTRY] OpenRouter failed. Trying Eden AI tertiary failover.")
                                failover_result = await eden_ai_brain_validate((market, orderbook))
                                if failover_result is not None:
                                    gemini_score, agent_scores, agent_reasoning = failover_result
                                    action, side, price = self._action_from_score(gemini_score, market)
                                else:
                                    _brain_use_deepseek = False
                                    return ConsensusResult(
                                        ticker=market.ticker, action="skip",
                                        consensus_score=0.5,
                                        agent_scores={"openrouter_failover": 0.5},
                                        agent_reasoning={"openrouter_failover": "OpenRouter + Eden AI failed"},
                                        recommended_side="yes", recommended_price=market.yes_ask,
                                        decision_tag="[OPENROUTER + EDEN FAILED]", validator="gemini",
                                        gemini_score=None, claude_score=None,
                                        judgment_size_multiplier=_judgment_size_mult,
                                    )
                            else:
                                _brain_use_deepseek = False
                                return ConsensusResult(
                                    ticker=market.ticker, action="skip",
                                    consensus_score=0.5,
                                    agent_scores={"openrouter_failover": 0.5},
                                    agent_reasoning={"openrouter_failover": "Fallback failed"},
                                    recommended_side="yes", recommended_price=market.yes_ask,
                                    decision_tag="[OPENROUTER FALLBACK FAILED]", validator="gemini",
                                    gemini_score=None, claude_score=None,
                                    judgment_size_multiplier=_judgment_size_mult,
                                )
                    else:
                        raise
                finally:
                    _brain_use_deepseek = False

        # Pre-screen gate — skip below threshold without touching Claude credits
        if gemini_score < config.GEMINI_PRESCREEN_THRESHOLD:
            logger.info(
                "  [GEMINI PRESCREENED] %s — score=%.3f < %.2f → skip (Claude call saved)",
                market.ticker, gemini_score, config.GEMINI_PRESCREEN_THRESHOLD,
            )
            return ConsensusResult(
                ticker=market.ticker, action="skip",
                consensus_score=gemini_score,
                agent_scores=agent_scores, agent_reasoning=agent_reasoning,
                recommended_side=side, recommended_price=price,
                decision_tag="[GEMINI PRESCREENED]", validator="gemini",
                inference_source=brain_inference_source,
                gemini_score=gemini_score, claude_score=None,
                judgment_size_multiplier=_judgment_size_mult,
            )

        # ── Phase 2 : Claude verification ─────────────────────────────────────
        if not config.GEMINI_ONLY_MODE and config.ANTHROPIC_API_KEY:
            try:
                claude_prob = await self._claude_validator.validate(
                    market, gemini_score, agent_reasoning
                )

                # Weighted blend: Gemini anchors, Claude refines
                combined = gemini_score * 0.60 + claude_prob * 0.40
                combined_action, combined_side, combined_price = self._action_from_score(combined, market)

                _all_scores    = {**agent_scores,   "claude_validator": claude_prob}
                _all_reasoning = {**agent_reasoning,
                                  "claude_validator": f"Claude confirmed: {claude_prob:.1%}"}

                if combined >= config.CONVICTION_THRESHOLD and combined_action != "skip":
                    logger.info(
                        "  [CLAUDE VERIFIED] %s — [GEMINI: %.2f | CLAUDE: %.2f] → combined=%.3f ✅ %s",
                        market.ticker, gemini_score, claude_prob, combined, combined_action,
                    )
                    return ConsensusResult(
                        ticker=market.ticker, action=combined_action,
                        consensus_score=combined,
                        agent_scores=_all_scores, agent_reasoning=_all_reasoning,
                        recommended_side=combined_side, recommended_price=combined_price,
                        decision_tag="[CLAUDE VERIFIED]", validator="claude",
                        inference_source=brain_inference_source,
                        gemini_score=gemini_score, claude_score=claude_prob,
                        judgment_size_multiplier=_judgment_size_mult,
                    )
                else:
                    logger.info(
                        "  [CLAUDE REJECTED] %s — [GEMINI: %.2f | CLAUDE: %.2f] → combined=%.3f < %.2f",
                        market.ticker, gemini_score, claude_prob, combined,
                        config.CONVICTION_THRESHOLD,
                    )
                    return ConsensusResult(
                        ticker=market.ticker, action="skip",
                        consensus_score=combined,
                        agent_scores=_all_scores, agent_reasoning=agent_reasoning,
                        recommended_side=side, recommended_price=price,
                        decision_tag="[CLAUDE REJECTED]", validator="claude",
                        inference_source=brain_inference_source,
                        gemini_score=gemini_score, claude_score=claude_prob,
                        judgment_size_multiplier=_judgment_size_mult,
                    )

            except Exception as exc:
                s = str(exc)
                _is_auth = any(k in s for k in ("401", "403", "UNAUTHENTICATED", "credit balance", "insufficient"))
                if _is_auth:
                    # Credits exhausted — switch bot to Gemini-only mode permanently for this session
                    config.GEMINI_ONLY_MODE = True
                    logger.warning(
                        "⚠️  Claude auth error — GEMINI_ONLY_MODE activated. Error: %s", exc
                    )
                    if _alert_fn is not None:
                        asyncio.create_task(_alert_fn(
                            "⚠️ **Claude Credits Exhausted** — Switching to **Pure Gemini Mode**.\n"
                            f"Bot will use Gemini scores directly (≥{config.CONVICTION_THRESHOLD:.0%} threshold).\n"
                            f"Error: {str(exc)[:120]}"
                        ))
                else:
                    logger.warning("Claude validator non-auth error (continuing with Gemini only): %s", exc)
                # Fall through to Gemini-only path below

        # ── Gemini-only path (GEMINI_ONLY_MODE or Claude unavailable/failed) ──
        tag = "[GEMINI VALIDATED]" if action != "skip" else "[GEMINI PRESCREENED]"
        logger.info(
            "  %s %s — [GEMINI: %.2f] → %s",
            tag, market.ticker, gemini_score, action,
        )
        return ConsensusResult(
            ticker=market.ticker, action=action,
            consensus_score=gemini_score,
            agent_scores=agent_scores, agent_reasoning=agent_reasoning,
            recommended_side=side, recommended_price=price,
            decision_tag=tag, validator="gemini",
            inference_source=brain_inference_source,
            gemini_score=gemini_score, claude_score=None,
            judgment_size_multiplier=_judgment_size_mult,
        )
