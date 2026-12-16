"""
config.py — Central configuration for KalshiBot v4.9.0-MASTER-AUTO (Cloud-Pure)
=======================================================

Loads all settings from the .env file via python-dotenv.
Every tunable parameter in the bot is defined here with its default value,
documented rationale, and — where relevant — the v1 value it replaced.

v2 redesign context
-------------------
This module was substantially revised after the March 14, 2026 incident in
which a v1 bot lost $42.91 in a single 2¢/295-contract trade.  Root causes
traced to this file:
  • MIN_EDGE_TIER01 was 0.05 (5%) — too low to filter marginal trades
  • MIN_MARKET_PRICE was 5¢ — allowed extreme long-shot exposure
  • RTI_BYPASS_CONVICTION_TIER01 was 0.75 — RTI bypass triggered too easily
  • No CONVICTION_THRESHOLD separate from CONSENSUS_THRESHOLD
  • No MAX_DAILY_LOSS_CENTS or dedicated kill-switch mechanism
  • No PRICE_FEED_* section — crypto prompts had no live price context

Section guide
-------------
  Kalshi API          — credentials and environment (demo / prod)
  Claude / Anthropic  — model selection; Haiku in paper, Sonnet in live
  Google / Gemini     — fallback AI when Claude is unavailable
  Price Feed          — three-tier live feed: Binance WS → CC WS → CoinGecko
  Agent weights       — must sum to 1.0; controls consensus blending
  Thresholds          — edge, conviction, RTI bypass (all raised in v2)
  Position sizing     — Kelly fraction, contract caps, balance guards
  Market filters      — price window, spread, OI, time-horizon, scan universe (optional)
  Portfolio alloc     — 80/20 crypto/traditional; 30% UPDOWN reserve
  Safety limits       — daily loss cap, drawdown kill-switch, kill file
  Alerting            — Discord webhook (email removed in v2)
  Polymarket CLOB     — optional cross-venue arb (Gamma + py-clob-client; Polygon chain_id)

Usage
-----
  import config
  print(config.CLAUDE_MODEL)     # auto-selected by PAPER_TRADING flag
  issues = config.validate_config()  # returns [] if all required keys are set

Changing values
---------------
Edit .env, not this file.  All settings respect environment variable overrides
so you can tune parameters without touching source code.
"""

import json
import os
from pathlib import Path
from dotenv import load_dotenv
from datetime import datetime

# ─── Version ─────────────────────────────────────────────────────────────────
__version__ = "4.9.0-MASTER-AUTO"
VERSION = __version__
# Note: this module intentionally uses plain Python types only (float, int, str, bool).
# Pydantic request/response models use simple str/float/int + Field(...) in kalshi_api.py / agents.py
# (no Annotated / confloat / constr) for predictable behavior across Linux/EC2 and local dev.

# ─── Load .env ───────────────────────────────────────────────────────────────
_env_path = Path(__file__).parent / ".env"
# Environment priority: terminal/environment variables must win over .env.
# Do NOT override existing env vars.
load_dotenv(_env_path)


def _env_strip(key: str) -> str:
    raw = os.getenv(key)
    return (raw or "").strip()


# google-genai warns if both env vars are set; prefer GOOGLE_API_KEY as the single source.
# Note: an empty GOOGLE_API_KEY= line in .env still sets the var to "" — treat as unset so
# GEMINI_API_KEY can supply the credential (common .env layout).
_GOOGLE_RAW = _env_strip("GOOGLE_API_KEY")
_GEMINI_RAW = _env_strip("GEMINI_API_KEY")
if _GOOGLE_RAW:
    os.environ.pop("GEMINI_API_KEY", None)


def _env_bool(key: str, default: bool = True) -> bool:
    """Read a boolean from env. True only for 'true', '1', 'yes' (case-insensitive, quotes stripped). Default only when key is missing or empty."""
    raw = os.getenv(key)
    if raw is None or raw.strip() == "":
        return default
    val = raw.strip().strip("'\"").lower()
    return val in ("true", "1", "yes")


def _env_int(key: str, default: int) -> int:
    """
    Integer from env — accepts '1000', '5.0', etc. (plain int('5.0') would raise;
    float-then-int is safe). Invalid values fall back to default.
    """
    raw = os.getenv(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(float(str(raw).strip().strip("'\"")))
    except (ValueError, TypeError, OverflowError):
        return default


def _env_float(key: str, default: float) -> float:
    """
    Float from env — accepts '0.25', '1e-2', '1000.0', etc.
    Invalid values fall back to default (never raises).
    """
    raw = os.getenv(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return float(str(raw).strip().strip("'\""))
    except (ValueError, TypeError, OverflowError):
        return default


# ─── Kalshi API ───────────────────────────────────────────────────────────────
KALSHI_API_KEY_ID: str = os.getenv("KALSHI_API_KEY_ID", "")
KALSHI_PRIVATE_KEY_PATH: str = os.getenv("KALSHI_PRIVATE_KEY_PATH", "kalshi_private_key.pem")

# Switch between demo and production
KALSHI_ENV: str = os.getenv("KALSHI_ENV", "demo")  # "demo" or "prod"

KALSHI_BASE_URLS = {
    "demo": "https://demo-api.kalshi.co/trade-api/v2",
    "prod":  "https://api.elections.kalshi.com/trade-api/v2",
}
KALSHI_BASE_URL: str = KALSHI_BASE_URLS[KALSHI_ENV]

# WebSocket — Kalshi docs: wss://{host}/trade-api/ws/v2 (same host as REST prod/demo).
# Legacy hosts trading.kalshi.com / api.kalshi.com are not in public DNS (NXDOMAIN).
KALSHI_WSS_URLS = {
    "demo": "wss://demo-api.kalshi.co/trade-api/ws/v2",
    "prod":  "wss://api.elections.kalshi.com/trade-api/ws/v2",
}
KALSHI_WSS_URL: str = os.getenv("KALSHI_WSS_URL", KALSHI_WSS_URLS[KALSHI_ENV])


# ─── Claude / Anthropic ──────────────────────────────────────────────────────
ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "")

# Model selection strategy:
#   PAPER_TRADE_MODEL  — used when PAPER_TRADING=true (cheap screening)
#   LIVE_TRADE_MODEL   — used when PAPER_TRADING=false (real money = better reasoning)
# Haiku is ~12x cheaper and 5-10x faster than Sonnet; calibration is sufficient
# when the statistical model (CoinGecko log-normal) does the quantitative heavy lifting.
PAPER_TRADE_MODEL: str = os.getenv("PAPER_TRADE_MODEL", "claude-haiku-4-5")
LIVE_TRADE_MODEL:  str = os.getenv("LIVE_TRADE_MODEL",  "claude-sonnet-4-6")

# Active model: auto-selected based on PAPER_TRADING flag
# Can be overridden by setting CLAUDE_MODEL directly in .env
_model_override: str = os.getenv("CLAUDE_MODEL", "")
CLAUDE_MODEL: str = _model_override if _model_override else (
    PAPER_TRADE_MODEL if _env_bool("PAPER_TRADING", True) else LIVE_TRADE_MODEL
)

# Max tokens per agent call — Haiku is fast, keep at 512; Sonnet same
CLAUDE_MAX_TOKENS: int = _env_int("CLAUDE_MAX_TOKENS", 512)


# Eden AI: tertiary Brain failover + Multi-Asset (KXETH/KXSOL/KXXRP) primary
EDEN_AI_API_KEY: str = os.getenv("EDEN_AI_API_KEY", "")
EDEN_AI_PROVIDERS: str = os.getenv("EDEN_AI_PROVIDERS", "google,anthropic,openai")

# SiliconFlow: tertiary Eye (high-speed DeepSeek V3 for 5s scans)
SILICONFLOW_API_KEY: str = os.getenv("SILICONFLOW_API_KEY", "")
SILICONFLOW_MODEL: str = os.getenv("SILICONFLOW_MODEL", "deepseek-ai/DeepSeek-V3")
SILICONFLOW_BASE_URL: str = os.getenv("SILICONFLOW_BASE_URL", "https://api.siliconflow.cn/v1")

# Groq: tertiary Eye after Gemini primary + Flash-Lite sniper
GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL: str = os.getenv("GROQ_MODEL", "llama-3.1-8b-instant")
GROQ_EDGE_THRESHOLD: float = _env_float("GROQ_EDGE_THRESHOLD", 0.12)  # 12% min edge to pass to Brain

# ─── Google / Gemini ─────────────────────────────────────────────────────────
# Accept either GEMINI_API_KEY or GOOGLE_API_KEY (both map to the same credential).
GEMINI_API_KEY: str = "" if _GOOGLE_RAW else _GEMINI_RAW
GOOGLE_API_KEY: str = _GOOGLE_RAW if _GOOGLE_RAW else _GEMINI_RAW
# google-genai reads GOOGLE_API_KEY from the environment in some code paths — mirror the merged value
# when the user only set GEMINI_API_KEY in `.env`, or when GOOGLE_API_KEY= was empty.
if GOOGLE_API_KEY and not _env_strip("GOOGLE_API_KEY"):
    os.environ["GOOGLE_API_KEY"] = GOOGLE_API_KEY

# ── Gemini stable stack (no -preview IDs; avoids scheduled preview shutdowns) ─
# Primary Eye (24/7 scanner / math edge)
GEMINI_EYE_MODEL: str = os.getenv("GEMINI_EYE_MODEL", "gemini-1.5-flash-8b")
# Sniper Eye (math edge): used after primary GEMINI_EYE_MODEL when that scan returns None
GEMINI_SNIPER_MODEL: str = os.getenv("GEMINI_SNIPER_MODEL", "gemini-2.5-flash-lite")
# Second attempt for Scout/sniper (e.g. Model Router Phase0) if primary sniper model errors out.
# Set empty to disable. Requires a recent google-genai (see requirements.txt).
GEMINI_SNIPER_FALLBACK_MODEL: str = os.getenv("GEMINI_SNIPER_FALLBACK_MODEL", "gemini-2.0-flash")
# Primary Brain (high-precision logic) — alias GEMINI_BRAIN_MODEL
# Stable IDs only (no -preview). Brain defaults match Eye unless overridden in .env.
GEMINI_FLASH_LITE_MODEL: str = os.getenv("GEMINI_FLASH_LITE_MODEL", "gemini-1.5-flash-8b")
GEMINI_BRAIN_MODEL: str = os.getenv("GEMINI_BRAIN_MODEL", GEMINI_FLASH_LITE_MODEL)
# Emergency fallback when Brain primary fails
GEMINI_EMERGENCY_MODEL: str = os.getenv("GEMINI_EMERGENCY_MODEL", "gemini-1.5-flash")

# Cap output tokens for Brain calls (output $ >> input $ on Flash-Lite)
GEMINI_BRAIN_MAX_OUTPUT_TOKENS: int = _env_int("GEMINI_BRAIN_MAX_OUTPUT_TOKENS", 256)
GEMINI_EYE_MAX_OUTPUT_TOKENS: int = _env_int("GEMINI_EYE_MAX_OUTPUT_TOKENS", 64)

# Legacy / optional Pro (not used in stable Eye/Brain/Emergency stack unless PRIMARY_LLM=gemini_pro forces it)
GEMINI_PRO_MODEL: str = os.getenv("GEMINI_PRO_MODEL", "gemini-2.5-pro")

# Legacy aliases — kept for backwards compat and the preflight check
GEMINI_FLASH_MODEL: str = GEMINI_FLASH_LITE_MODEL
GEMINI_MODEL: str       = GEMINI_FLASH_LITE_MODEL

# PRIMARY_LLM selects which cloud provider agents call first (Gemini / Claude only):
#   "gemini_flash"  — Gemini Flash Lite primary, Claude validator  (~$6-25/week)  ✅ DEFAULT
#   "gemini_pro"    — Gemini 2.5 Pro primary, Claude validator     (~$73/week)
#   "claude"        — Claude primary, Gemini fallback (original)   (~$173/week on Haiku)
#
# Unknown values are coerced to gemini_flash at runtime (no local LLM backends).
PRIMARY_LLM: str = os.getenv("PRIMARY_LLM", "gemini_flash")

AI_FALLBACK_ENABLED: bool = os.getenv("AI_FALLBACK_ENABLED", "true").lower() == "true"

# Safety switch for automated liquidation on black-swan events.
# If false, the bot will only alert (no cancel/close actions).
AUTO_PANIC_ENABLED: bool = _env_bool("AUTO_PANIC_ENABLED", True)

# ── Gemini-first dual-model strategy ─────────────────────────────────────────
# Phase 1 — Gemini pre-screens all markets:
#   If Gemini score < GEMINI_PRESCREEN_THRESHOLD → SKIP immediately (saves Claude credits)
#   If Gemini score ≥ GEMINI_PRESCREEN_THRESHOLD → escalate to Claude validator
# Phase 2 — Claude verification (only when Gemini is confident):
#   Both Gemini + Claude must agree on CONVICTION_THRESHOLD to trade
#   If Claude returns 401/403 → auto-switch to GEMINI_ONLY_MODE + Discord alert
GEMINI_PRESCREEN_THRESHOLD: float = _env_float("GEMINI_PRESCREEN_THRESHOLD", 0.85)

# Runtime flag — when True, Claude is not used (Gemini API and/or OpenRouter Trinity only).
# Default True: Claude is removed from the bot for now; set GEMINI_ONLY_MODE=false to re-enable.
# In GEMINI_ONLY_MODE, Gemini scores are used directly against CONVICTION_THRESHOLD.
# With OPENROUTER_TRINITY_PRIMARY + OPENROUTER_API_KEY, Eye/Brain use OpenRouter; direct
# GOOGLE_API_KEY is optional (siphon / backup only).
GEMINI_ONLY_MODE: bool = os.getenv("GEMINI_ONLY_MODE", "true").lower() == "true"

# ─── Daily AI spend cap (v4.9 sentry — OpenRouter + Gemini, UTC day) ───────────
# Wired to DailyBudgetMonitor in bot.py (and alerts). Override via .env if needed.
DAILY_AI_SPEND_CAP_USD: float = _env_float("DAILY_AI_SPEND_CAP_USD", 5.0)
AI_SPEND_STATE_PATH: str = os.getenv("AI_SPEND_STATE_PATH", "data/daily_ai_spend.json")
# When the API returns no usage_metadata, charge a tiny nominal amount per call
AI_SPEND_FALLBACK_USD_PER_CALL: float = _env_float("AI_SPEND_FALLBACK_USD_PER_CALL", 0.00015)
# USD per million tokens (input, output) — conservative budgeting (substring match on model id)
GEMINI_SPEND_RATES_USD_PER_MTOK: dict[str, tuple[float, float]] = {
    # Longer keys first for substring matching (see DailyBudgetMonitor._rate_key)
    "gemini-1.5-flash-8b": (0.08, 0.40),
    "gemini-2.5-flash-lite": (0.20, 1.00),
    "gemini-1.5-flash": (0.10, 0.45),
    "__default__": (0.20, 1.00),
}

# ─── OpenRouter Trinity (primary) + Gemini siphon fallback ───────────────────
# When OPENROUTER_TRINITY_PRIMARY=true and OPENROUTER_API_KEY is set:
#   Scout (Eye) → OPENROUTER_OR_EYE; Brain picks SNIPER vs QUANT by edge vs thresholds.
# On OpenRouter 429/402/5xx → Discord alert + same request via Gemini API.
OPENROUTER_API_KEY: str = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_TRINITY_PRIMARY: bool = _env_bool("OPENROUTER_TRINITY_PRIMARY", True)
# OpenRouter model IDs (no -preview strings)
# Default must be a slug OpenRouter still routes (gemini-flash-1.5-8b was removed → 404 preflight).
OPENROUTER_OR_EYE: str = os.getenv("OPENROUTER_OR_EYE", "google/gemini-2.0-flash-001")
OPENROUTER_OR_SNIPER: str = os.getenv(
    "OPENROUTER_OR_SNIPER", "meta-llama/llama-3.1-8b-instruct"
)
OPENROUTER_OR_QUANT: str = os.getenv("OPENROUTER_OR_QUANT", "deepseek/deepseek-chat")
# Phase 0 Scout (model_router / sniper eye) when no direct GOOGLE_API_KEY — OpenRouter Gemini slug
# Default aligns with OPENROUTER_OR_EYE (reliable slug). Override with e.g.
# google/gemini-2.0-flash-lite-preview-02-05:free for zero-cost tiers when OpenRouter routes it.
OPENROUTER_PHASE0_SCOUT_MODEL: str = os.getenv(
    "OPENROUTER_PHASE0_SCOUT_MODEL",
    "google/gemini-2.0-flash-001",
)
# Tight cap for Phase 0 Scout (direct Gemini or OpenRouter path)
GEMINI_SCOUT_MAX_OUTPUT_TOKENS: int = _env_int("GEMINI_SCOUT_MAX_OUTPUT_TOKENS", 64)
# Brain routing: edge in [SNIPER_MIN, QUANT_MIN) → sniper; edge >= QUANT_MIN → quant
OR_SNIPER_EDGE_MIN: float = _env_float("OR_SNIPER_EDGE_MIN", 0.12)
OR_QUANT_EDGE_MIN: float = _env_float("OR_QUANT_EDGE_MIN", 0.20)
# Estimated $ when OpenRouter omits usage (conservative)
OPENROUTER_SPEND_FALLBACK_USD_PER_CALL: float = _env_float(
    "OPENROUTER_SPEND_FALLBACK_USD_PER_CALL", 0.00025
)
# Default $/M-tok rates when no model key matches (see agents._record_openrouter_from_completion)
OPENROUTER_SPEND_DEFAULT_IN_USD_PER_MTOK: float = _env_float(
    "OPENROUTER_SPEND_DEFAULT_IN_USD_PER_MTOK", 0.10
)
OPENROUTER_SPEND_DEFAULT_OUT_USD_PER_MTOK: float = _env_float(
    "OPENROUTER_SPEND_DEFAULT_OUT_USD_PER_MTOK", 0.25
)
# USD per million tokens for OpenRouter-style usage (optional budgeting)
OPENROUTER_SPEND_RATES_USD_PER_MTOK: dict[str, tuple[float, float]] = {
    "deepseek/deepseek-chat": (0.14, 0.28),
    "meta-llama/llama-3.1-8b-instruct": (0.05, 0.08),
    "google/gemini-2.0-flash-001": (0.10, 0.40),
    "google/gemini-flash-1.5-8b": (0.04, 0.15),
    "__default__": (
        OPENROUTER_SPEND_DEFAULT_IN_USD_PER_MTOK,
        OPENROUTER_SPEND_DEFAULT_OUT_USD_PER_MTOK,
    ),
}
# OpenRouter: attribution (passed as extra_body on completions; referer/title also as client headers)
OPENROUTER_HTTP_REFERER: str = os.getenv("OPENROUTER_HTTP_REFERER", "https://kalshi.com")
OPENROUTER_APP_TITLE: str = os.getenv("OPENROUTER_APP_TITLE", "KalshiBot")
# SENTINEL-X parallel Eye: DeepSeek-class model on OpenRouter (run in parallel with Gemini Sniper Eye)
OPENROUTER_DEEPSEEK_EYE_MODEL: str = os.getenv(
    "OPENROUTER_DEEPSEEK_EYE_MODEL", "deepseek/deepseek-chat"
)

# ─── SENTINEL-X (event-driven eye + price gate) ──────────────────────────────
SENTINEL_X_PARALLEL_EYE: bool = _env_bool("SENTINEL_X_PARALLEL_EYE", True)
SENTINEL_JUDGMENT_DISAGREE_THRESHOLD: float = _env_float(
    "SENTINEL_JUDGMENT_DISAGREE_THRESHOLD", 0.20
)
SENTINEL_JUDGMENT_SIZE_HALVING: float = _env_float(
    "SENTINEL_JUDGMENT_SIZE_HALVING", 0.5
)
# Tier 2/3: skip full Trinity if YES mid moved < this fraction since last AI eval (0.005 = 0.5%)
SENTINEL_X_PRICE_GATE_ENABLED: bool = _env_bool("SENTINEL_X_PRICE_GATE_ENABLED", True)
SENTINEL_MIN_PRICE_MOVE_PCT: float = _env_float("SENTINEL_MIN_PRICE_MOVE_PCT", 0.005)
SENTINEL_PRICE_GATE_TIER01_PASSTHROUGH: bool = _env_bool(
    "SENTINEL_PRICE_GATE_TIER01_PASSTHROUGH", True
)
# Optional JSON: {"KXBTCD-26MAR20-T74000":[50,55]} — YES-mid cent levels; crossing triggers AI
_SENTINEL_TG = os.getenv("SENTINEL_PRICE_TARGET_CENTS_JSON", "").strip()
SENTINEL_PRICE_TARGET_CENTS: dict[str, list[float]] = {}
if _SENTINEL_TG:
    try:
        _parsed = json.loads(_SENTINEL_TG)
        if isinstance(_parsed, dict):
            SENTINEL_PRICE_TARGET_CENTS = {
                str(k): [float(x) for x in v]
                for k, v in _parsed.items()
                if isinstance(v, list)
            }
    except Exception:
        pass

# ─── Auto-Switch Failover (Gemini → DeepSeek) ─────────────────────────────────
# When Gemini returns 429 / QuotaExceeded, switch Brain to DeepSeek for 4 hours.
DEEPSEEK_FAILOVER_MODEL: str = os.getenv("DEEPSEEK_FAILOVER_MODEL", "deepseek/deepseek-chat")
FAILOVER_DURATION_SECONDS: int = _env_int("FAILOVER_DURATION_SECONDS", 14400)   # 4 hours
FAILOVER_GROQ_EDGE_MIN: float = _env_float("FAILOVER_GROQ_EDGE_MIN", 0.15)     # only use backup when Groq edge > 15%
BACKUP_MODEL_DAILY_BUDGET_CENTS: int = _env_int("BACKUP_MODEL_DAILY_BUDGET_CENTS", 100)  # $1.00/day cap


# ─── Price Feed (tiered WebSocket + REST) ────────────────────────────────────
# Tier 1: Binance WebSocket — no key required (public stream)
#
# Tier 2: CryptoCompare WebSocket — free API key required
#   Sign up at: https://www.cryptocompare.com/cryptopian/api-keys
#   Free tier: 100,000 msgs/month, plenty for our 5 symbols
CRYPTOCOMPARE_API_KEY: str = os.getenv("CRYPTOCOMPARE_API_KEY", "")

# Tier 3: CoinGecko REST polling — optional Demo key for higher rate limits
#   Sign up at: https://www.coingecko.com/en/api
#   Without a key: anonymous free tier (30 req/min — sufficient for 30 s polling)
#   With Demo key: 10,000 req/month + access to more altcoins
COINGECKO_DEMO_API_KEY: str = os.getenv("COINGECKO_DEMO_API_KEY", "")

# How often (seconds) CoinGecko REST falls back polls (Tier 3 only)
PRICE_FEED_POLL_INTERVAL: float = _env_float("PRICE_FEED_POLL_INTERVAL", 30.0)

# Symbols tracked by the price feed manager (must be in Binance + CoinGecko ID maps)
PRICE_FEED_SYMBOLS: list[str] = ["BTC", "ETH", "SOL", "XRP", "DOGE"]


# ─── Agent weights (must sum to 1.0) ─────────────────────────────────────────
AGENT_WEIGHTS = {
    "forecasting": 0.40,
    "sentiment":   0.25,
    "risk":        0.15,
    "arbitrage":   0.15,
    "secondary":   0.05,
}

# Minimum weighted consensus score to place a trade
CONSENSUS_THRESHOLD: float = _env_float("CONSENSUS_THRESHOLD", 0.65)
# Conviction threshold: capture smaller edges with tiered sizing (0.55 = more trades, bankroll protected by size)
CONVICTION_THRESHOLD: float = _env_float("CONVICTION_THRESHOLD", 0.55)

# Minimum edge (win_prob - implied_prob) required to trade
MINIMUM_EDGE_THRESHOLD: float = _env_float("MINIMUM_EDGE_THRESHOLD", 0.08)
# Sentinel-X growth-phase min edge (fractional). Alias: MIN_EDGE_THRESHOLD.
MIN_EDGE_THRESHOLD: float = _env_float("MIN_EDGE_THRESHOLD", 0.03)
# Minimum edge to trade (default ties to MIN_EDGE_THRESHOLD)
MIN_EDGE: float = _env_float("MIN_EDGE", MIN_EDGE_THRESHOLD)
# Tier 0 (15m UPDOWN scalps): minimum edge (must be <= MIN_EDGE)
MIN_EDGE_TIER01: float = _env_float("MIN_EDGE_TIER01", MIN_EDGE_THRESHOLD)
# Tier 1 (Hourly KXBTCD/KXETHD): 10% — less volatile than 15m, accept slightly smaller edge
MIN_EDGE_TIER1_HOURLY: float = _env_float("MIN_EDGE_TIER1_HOURLY", 0.05)
# Hourly strikes: skip if open_interest < this (avoid illiquid OTM strikes)
HOURLY_MIN_OPEN_INTEREST: int = _env_int("HOURLY_MIN_OPEN_INTEREST", 100)
# Stop placing new Hourly trades this many seconds before expiration (e.g. 900 = 15 min)
HOURLY_NO_NEW_TRADE_SECONDS: int = _env_int("HOURLY_NO_NEW_TRADE_SECONDS", 900)

# Arbitrage: minimum spread (in cents) before ArbitrageAgent flags an opportunity
ARBITRAGE_MIN_SPREAD: int = _env_int("ARBITRAGE_MIN_SPREAD", 2)

# Price Delta Filter: only trade when Distance to Strike (|RTI - strike| / strike) > this (e.g. 0.5%)
MIN_DISTANCE_TO_STRIKE_PCT: float = _env_float("MIN_DISTANCE_TO_STRIKE_PCT", 0.005)

# When RTI is unavailable, allow Tier 0/1 UPDOWN trades if score >= this.
# Raised from 0.75 to 0.82 — ensures only high-conviction signals bypass RTI check.
RTI_BYPASS_CONVICTION_TIER01: float = _env_float("RTI_BYPASS_CONVICTION_TIER01", 0.82)

# Optional: NewsAPI.org key for extra news source (free tier ~100 req/day). If set, we check Google + CoinDesk + NewsAPI.
NEWSAPI_KEY: str = os.getenv("NEWSAPI_KEY", "")


# ─── Position sizing (Kelly Criterion + Tiered sizing) ────────────────────────
KELLY_FRACTION: float = _env_float("KELLY_FRACTION", 0.15)   # fractional Kelly
MAX_POSITION_PCT: float = _env_float("MAX_POSITION_PCT", 0.10)  # max 10% of bankroll per trade
MIN_CONTRACTS: int = _env_int("MIN_CONTRACTS", 1)
MAX_CONTRACTS: int = 5
# Tiered sizing: base bet in dollars; multiplier from edge/conviction (Tier 1=$1, Tier 2=$3, Tier 3=$10)
BASE_BET_SIZE: float = _env_float("BASE_BET_SIZE", 1.0)
# `calculate_order_size` ladder (edge × conviction) — see KalshiBot.calculate_order_size in bot.py
TIER_ORDER_SIZE_TIER3_MIN_EDGE: float = _env_float("TIER_ORDER_SIZE_TIER3_MIN_EDGE", 0.10)
TIER_ORDER_SIZE_TIER3_MIN_CONVICTION: float = _env_float("TIER_ORDER_SIZE_TIER3_MIN_CONVICTION", 0.80)
TIER_ORDER_SIZE_TIER2_MIN_EDGE: float = _env_float("TIER_ORDER_SIZE_TIER2_MIN_EDGE", 0.06)
TIER_ORDER_SIZE_TIER2_MIN_CONVICTION: float = _env_float("TIER_ORDER_SIZE_TIER2_MIN_CONVICTION", 0.65)
TIER_ORDER_SIZE_MULT_TIER2: float = _env_float("TIER_ORDER_SIZE_MULT_TIER2", 3.0)
TIER_ORDER_SIZE_MULT_TIER3: float = _env_float("TIER_ORDER_SIZE_MULT_TIER3", 10.0)
# Safety rail: skip all new trades if total open position exposure exceeds this (dollars)
MAX_TOTAL_EXPOSURE: float = _env_float("MAX_TOTAL_EXPOSURE", 50.0)


# ─── Market filters ───────────────────────────────────────────────────────────
# Default Kalshi `market.category` allowlist when ALLOWED_CATEGORIES is not set in .env.
DEFAULT_ALLOWED_CATEGORIES: tuple[str, ...] = (
    "Crypto",
    "Sports",
    "Politics",
    "Economics",
    "Mentions",
    "Companies",
)


def _parse_allowed_categories() -> list[str]:
    """
    Whitelist for Kalshi ``market.category`` (see ``KalshiBot._market_matches_allowed_category``).

    - Env **missing**: use ``DEFAULT_ALLOWED_CATEGORIES``.
    - ``ALLOWED_CATEGORIES=`` (empty string): **[]** → no category gate (all categories pass this step).
    - ``ALLOWED_CATEGORIES=Crypto,Sports,...``: comma-separated labels (trimmed).

    Crypto markets still pass the gate when non-empty via ``_is_crypto_market`` in ``bot.py``.
    """
    raw = os.getenv("ALLOWED_CATEGORIES")
    if raw is None:
        return list(DEFAULT_ALLOWED_CATEGORIES)
    raw = raw.strip()
    if not raw:
        return []
    return [x.strip() for x in raw.split(",") if x.strip()]


ALLOWED_CATEGORIES: list[str] = _parse_allowed_categories()

# Legacy: when True, pre-scan only allows BTC/ETH/SOL(weekly) by ticker/title (old behavior).
# When False (default), universe is governed by ALLOWED_CATEGORIES (and other filters).
SCAN_CRYPTO_UNDERLYINGS_ONLY: bool = _env_bool("SCAN_CRYPTO_UNDERLYINGS_ONLY", False)

# ─── Crypto trading ──────────────────────────────────────────────────────────
# Ticker prefixes for crypto markets — informational; gating uses ALLOWED_CATEGORIES + _is_crypto_market
CRYPTO_PREFIXES: list[str] = ["KXBTC", "KXETH"]
# If crypto market closes within this many hours, switch to overdrive sleep mode
CRYPTO_OVERDRIVE_HOURS: int = _env_int("CRYPTO_OVERDRIVE_HOURS", 4)
# Max sleep (seconds) when in crypto overdrive mode (bot enforces cap at 45s in code)
CRYPTO_OVERDRIVE_SLEEP_SECS: int = _env_int("CRYPTO_OVERDRIVE_SLEEP_SECS", 45)

# Price window: only trade markets where best price is between these bounds
# Raised floor from 5c to 8c — sub-8c markets are extreme long shots with almost no edge.
# Lowered ceiling from 90c to 88c — sub-12c NO cost (88c YES = 12c NO) is similarly poor.
MIN_MARKET_PRICE: int = _env_int("MIN_MARKET_PRICE", 8)    # cents
MAX_MARKET_PRICE: int = _env_int("MAX_MARKET_PRICE", 88)   # cents

# Minimum open interest (contracts) — avoids illiquid markets
MIN_OPEN_INTEREST: int = _env_int("MIN_OPEN_INTEREST", 100)

# Close-time horizon: only trade markets that expire within N days
# Relaxed Professional Tier: Horizon = 365 days
MAX_DAYS_TO_CLOSE: int = _env_int("MAX_DAYS_TO_CLOSE", 365)
MIN_DAYS_TO_CLOSE: int = _env_int("MIN_DAYS_TO_CLOSE", 0)    # 0 = no minimum

# Liquidity & Spread guards
# Relaxed Professional Tier: Max spread = 15c
MAX_SPREAD_CENTS: int = _env_int("MAX_SPREAD_CENTS", 15)

# ─── Execution Guardrails ────────────────────────────────────────────────
# Block any single order larger than this value (USD) to prevent runaway sizing.
MAX_ORDER_VALUE_DOLLARS: float = _env_float("MAX_ORDER_VALUE_DOLLARS", 50.0)

# Hard execution cap (USD) for a single order.
# Requirement: block orders > this amount immediately.
# Alias: MAX_BET_SIZE_USD (operator-friendly name).
MAX_BET_SIZE_USD: float = _env_float("MAX_BET_SIZE_USD", 15.00)
MAX_SINGLE_ORDER_USD: float = max(
    _env_float("MAX_SINGLE_ORDER_USD", MAX_BET_SIZE_USD),
    MAX_BET_SIZE_USD,
)
MAX_POSITION_PER_MARKET_USD: float = _env_float("MAX_POSITION_PER_MARKET_USD", 15.00)

# ─── Weekend Sensitivity Profile ─────────────────────────────────────────
# Saturday/Sunday: lower liquidity → tighten spread guard and halve Kelly size.
if datetime.now().weekday() in (5, 6):
    MAX_SPREAD_CENTS = 8
    KELLY_FRACTION = 0.10

# Portfolio Concentration: don't put more than 10% of balance into the same series
MAX_PCT_OF_BALANCE_PER_SERIES: float = 0.25      # 25% max per event series
CRYPTO_MAX_RISK_MULTIPLIER: float = 1.5           # Aggressive crypto scaling

# Markets to fetch per scan cycle
MARKETS_PER_CYCLE: int = 500

# Max markets to AI-evaluate per tier per cycle (prevents 198×3 LLM calls per cycle).
# Tier 3 is capped hardest — weekly/long-term markets rarely have urgent edge.
MAX_EVAL_TIER0: int = _env_int("MAX_EVAL_TIER0", 5)
MAX_EVAL_TIER1: int = _env_int("MAX_EVAL_TIER1", 10)
MAX_EVAL_TIER2: int = _env_int("MAX_EVAL_TIER2", 15)
MAX_EVAL_TIER3: int = _env_int("MAX_EVAL_TIER3", 25)

# ─── Portfolio Allocation (Partitioning) ────────────────────────────────────
CRYPTO_ALLOCATION_PCT: float = 0.80
TRADITIONAL_ALLOCATION_PCT: float = 0.20
SAFETY_BUFFER_PCT: float = 0.00
# 30% of Crypto War Chest reserved for UPDOWN 15-min scalps; cannot be used for Friday/longer crypto
UPDOWN_RESERVE_PCT: float = 0.30


# ─── Bot loop ─────────────────────────────────────────────────────────────────
SCAN_INTERVAL_SECONDS: int = _env_int("SCAN_INTERVAL_SECONDS", 60)  # pause between cycles
# Must respect terminal env overrides (ignore .env when user sets it).
PAPER_TRADING: bool = os.environ.get("PAPER_TRADING", "True").lower() == "true"

# ─── Live trading CLI guard (bot.py --trading-money) ──────────────────────────
# When REQUIRE_LIVE_CONFIRM=true (default), refusing to start with --trading-money
# unless CONFIRM_LIVE_TRADING=true is set in the environment / .env.
REQUIRE_LIVE_CONFIRM: bool = _env_bool("REQUIRE_LIVE_CONFIRM", True)
CONFIRM_LIVE_TRADING: bool = _env_bool("CONFIRM_LIVE_TRADING", False)


# ─── Headless / VPS paths ────────────────────────────────────────────────────
# Use Path(__file__).parent so the bot resolves files relative to its own
# directory — not the CWD.  Crucial for Docker / systemd / VPS deployments
# where the working directory may differ from the source tree.
_BOT_DIR: Path = Path(__file__).parent

# ─── Database ─────────────────────────────────────────────────────────────────
DB_PATH: str = os.getenv("DB_PATH", str(_BOT_DIR / "trades.db"))


# ─── Safety Limits ────────────────────────────────────────────────────────────
MAX_DAILY_LOSS_CENTS: int = _env_int("MAX_DAILY_LOSS_CENTS", 5000)    # Stop if down $50 today
MAX_DRAWDOWN_PCT: float = 0.20                                                # 20% Hard Stop
# _env_int uses float-then-int — accepts "1000" and "1000.0" from .env without crashing
MIN_BALANCE_CENTS: int = _env_int("MIN_BALANCE_CENTS", 1000)
KILL_SWITCH_FILE: str = os.getenv("KILL_SWITCH_FILE", str(_BOT_DIR / "kill_switch.txt"))   # Create this file to halt bot

# Max open positions — allows sniping new crypto while older positions are still open
MAX_OPEN_POSITIONS: int = _env_int("MAX_OPEN_POSITIONS", 40)


# ─── HTTP clients (agents.py httpx — AI API calls) ───────────────────────────
# Shared read/connect timeouts; tune without editing agents.py.
HTTP_TIMEOUT_SECONDS: float = _env_float("HTTP_TIMEOUT_SECONDS", 120.0)
HTTP_CONNECT_TIMEOUT_SECONDS: float = _env_float("HTTP_CONNECT_TIMEOUT_SECONDS", 30.0)

# ─── Statistical crypto context (log-normal GBM hint in agents._build_crypto_context) ─
CRYPTO_GBM_SIGMA_ANNUAL: float = _env_float("CRYPTO_GBM_SIGMA_ANNUAL", 0.85)

# ─── Polymarket CLOB (Polygon, cross-venue arb) ─────────────────────────────
# Used by polymarket_api.py + arb_agent.py. Order-book reads work without keys;
# L2 auth is required before any live order placement (still gated by POLY_ARB_SIMULATION_MODE).
POLY_CLOB_HOST: str = os.getenv("POLY_CLOB_HOST", "https://clob.polymarket.com").rstrip("/")
POLY_GAMMA_HOST: str = os.getenv("POLY_GAMMA_HOST", "https://gamma-api.polymarket.com").rstrip("/")
POLY_CHAIN_ID: int = _env_int("POLY_CHAIN_ID", 137)
POLY_API_KEY: str = os.getenv("POLY_API_KEY", "")
POLY_API_SECRET: str = os.getenv("POLY_API_SECRET", "")
POLY_API_PASSPHRASE: str = os.getenv("POLY_API_PASSPHRASE", "")
POLY_PRIVATE_KEY: str = os.getenv("POLY_PRIVATE_KEY", "").strip()
POLY_ADDRESS: str = os.getenv("POLY_ADDRESS", "").strip()  # funder / EOA address
POLY_ARB_ENABLED: bool = _env_bool("POLY_ARB_ENABLED", True)
POLY_ARB_SIMULATION_MODE: bool = _env_bool("POLY_ARB_SIMULATION_MODE", True)
POLY_ARB_TOP_KALSHI: int = _env_int("POLY_ARB_TOP_KALSHI", 5)
POLY_ARB_MIN_LOCKIN_EDGE: float = _env_float("POLY_ARB_MIN_LOCKIN_EDGE", 0.003)
POLY_ARB_MATCH_MIN_SCORE: float = _env_float("POLY_ARB_MATCH_MIN_SCORE", 0.38)
POLY_ARB_MAX_GAMMA_REQUESTS_PER_CYCLE: int = _env_int("POLY_ARB_MAX_GAMMA_REQUESTS_PER_CYCLE", 12)
POLY_ARB_CLOB_CONCURRENCY: int = _env_int("POLY_ARB_CLOB_CONCURRENCY", 3)
# Live two-leg test sizing (USD notional per venue; Kalshi uses cents = floor(100 * leg))
POLY_ARB_LIVE_LEG_USD: float = _env_float("POLY_ARB_LIVE_LEG_USD", 2.0)
# Polymarket CLOB balance API returns collateral in smallest units (USDC 6 decimals on Polygon)
POLY_COLLATERAL_BALANCE_DIVISOR: float = _env_float("POLY_COLLATERAL_BALANCE_DIVISOR", 1_000_000.0)
# If Polymarket collateral is temporarily unreachable but combined-equity guardrails must remain stable,
# use this operator-controlled fallback (USD).
POLY_COLLATERAL_FALLBACK_USD: float = _env_float("POLY_COLLATERAL_FALLBACK_USD", 230.00)

# ─── Logging ──────────────────────────────────────────────────────────────────
LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
LOG_FILE: str = os.getenv("LOG_FILE", str(_BOT_DIR / "bot.log"))


# ─── Health Check (Task 3b) ───────────────────────────────────────────────────
# aiohttp HTTP endpoint — external supervisors (Docker HEALTHCHECK, UptimeRobot)
# poll GET /health.  Returns 500 if no cycle has completed in 120 s.
HEALTH_CHECK_PORT: int = _env_int("HEALTH_CHECK_PORT", 8080)
HEALTH_CHECK_STALE_SECS: int = _env_int("HEALTH_CHECK_STALE_SECS", 120)

# ─── Alerting (Discord only) ──────────────────────────────────────────────────
# Discord webhook for real-time trade alerts
DISCORD_WEBHOOK_URL: str = os.getenv("DISCORD_WEBHOOK_URL", "")
# Your Discord user ID for @mention pings (leave blank to use @everyone)
DISCORD_USER_ID: str = os.getenv("DISCORD_USER_ID", "")

# Panic notifications: when true, use @here instead of @everyone in Discord embeds
# to produce a high-priority buzz.
DISCORD_PANIC_USE_HERE: bool = _env_bool("DISCORD_PANIC_USE_HERE", False)

# Daily operational embed (Discord via notifier.py) — local wall-clock time
MORNING_REPORT_ENABLED: bool = _env_bool("MORNING_REPORT_ENABLED", True)
MORNING_REPORT_HOUR_LOCAL: int = max(0, min(23, _env_int("MORNING_REPORT_HOUR_LOCAL", 8)))
MORNING_REPORT_TIMEZONE: str = os.getenv("MORNING_REPORT_TIMEZONE", "America/New_York")

# Daily / Weekly / Monthly equity P&L (Kalshi + Polymarket) → CSV + Discord (pnl_tracker.py)
PNL_REPORT_ENABLED: bool = _env_bool("PNL_REPORT_ENABLED", True)
# Empty string → same timezone as MORNING_REPORT_TIMEZONE
PNL_REPORT_TIMEZONE: str = os.getenv("PNL_REPORT_TIMEZONE", "")
DRY_RUN_MODE: bool = _env_bool("DRY_RUN_MODE", False)

# P&L ground truth:
# - "kalshi" (default): use Kalshi live cash balance as source of truth for equity P&L.
# - "kalshi+polymarket": legacy behavior (Kalshi USD + Polymarket collateral USDC).
PNL_SOURCE_OF_TRUTH: str = (os.getenv("PNL_SOURCE_OF_TRUTH", "kalshi+polymarket") or "kalshi+polymarket").strip().lower()
# If the existing CSV looks like a smoke-test artifact (e.g. $10,000 anchors on a small account),
# rotate it aside so live tracking resumes from real balances.
PNL_SANITIZE_TRACK_BOOK: bool = _env_bool("PNL_SANITIZE_TRACK_BOOK", True)
# Safety: only write fake rows to the real CSV when explicitly enabled.
PNL_TEST_WRITE_CSV: bool = _env_bool("PNL_TEST_WRITE_CSV", False)

# ─── Scout fast-path (latency) ───────────────────────────────────────────────
# Prefer direct providers to avoid OpenRouter hop. If empty, auto-select based on configured keys.
# Values: "google" | "anthropic" | "openrouter"
SCOUT_FASTPATH_PROVIDER: str = (os.getenv("SCOUT_FASTPATH_PROVIDER", "") or "").strip().lower()
# If true, do NOT fall back to OpenRouter for Phase0 Scout when a direct provider is configured.
SCOUT_BYPASS_OPENROUTER: bool = _env_bool("SCOUT_BYPASS_OPENROUTER", False)
# Fast Scout model for Anthropic (small, low-latency). Defaults to paper model.
ANTHROPIC_SCOUT_MODEL: str = os.getenv("ANTHROPIC_SCOUT_MODEL", PAPER_TRADE_MODEL)

# ─── WebSocket “Never-Polling” Mode ──────────────────────────────────────────
# If true: when WSS drops and cannot reconnect quickly, crash the process so PM2 restarts it.
WSS_NEVER_POLLING_MODE: bool = _env_bool("WSS_NEVER_POLLING_MODE", False)
WSS_RECONNECT_DEADLINE_SECONDS: float = _env_float("WSS_RECONNECT_DEADLINE_SECONDS", 5.0)


# ─── Placeholder guard ────────────────────────────────────────────────────────
# Any value in this set is treated as "not configured" and triggers a warning.
# Applied to every API key before the key is used to make a real network call.
_PLACEHOLDER_KEYS: frozenset[str] = frozenset({
    "",
    "YOUR_KEY_HERE",
    "your_key_here",
    "PASTE_YOUR_KEY_HERE",
    "changeme",
    "<your_key>",
})


# ─── Validation ──────────────────────────────────────────────────────────────
def validate_config() -> list[str]:
    """
    Return a list of missing / invalid config issues.

    Checks:
      • KALSHI_API_KEY_ID  — must be set and not a placeholder
      • KALSHI_PRIVATE_KEY_PATH — file must exist on disk
      • AI keys           — Kalshi + valid AI path (Anthropic/Gemini and/or OpenRouter Trinity per flags)
      • AGENT_WEIGHTS     — must sum to 1.0
      • API key placeholders — warn if any key looks like a template value
    """
    issues = []

    # ── Kalshi ────────────────────────────────────────────────────────────────
    if not KALSHI_API_KEY_ID or KALSHI_API_KEY_ID in _PLACEHOLDER_KEYS:
        issues.append(
            "KALSHI_API_KEY_ID is not set or is still a placeholder. "
            "Copy your Key ID from Kalshi → Settings → API Keys."
        )
    if not Path(KALSHI_PRIVATE_KEY_PATH).exists():
        issues.append(
            f"KALSHI_PRIVATE_KEY_PATH '{KALSHI_PRIVATE_KEY_PATH}' not found. "
            "Run: openssl genrsa -out kalshi_private_key.pem 2048"
        )

    # ── AI keys ───────────────────────────────────────────────────────────────
    _anthropic_ok = bool(ANTHROPIC_API_KEY) and ANTHROPIC_API_KEY not in _PLACEHOLDER_KEYS
    _google_ok = bool(GOOGLE_API_KEY) and GOOGLE_API_KEY not in _PLACEHOLDER_KEYS
    _or_ok = bool(OPENROUTER_API_KEY) and OPENROUTER_API_KEY not in _PLACEHOLDER_KEYS
    if GEMINI_ONLY_MODE:
        if OPENROUTER_TRINITY_PRIMARY:
            if not _or_ok:
                issues.append(
                    "OPENROUTER_API_KEY is required when OPENROUTER_TRINITY_PRIMARY=true (v4.9 Trinity)."
                )
            if not _or_ok and not _google_ok:
                issues.append(
                    "At least one of OPENROUTER_API_KEY or GOOGLE_API_KEY is required when "
                    "GEMINI_ONLY_MODE=true (OpenRouter Trinity or direct Gemini)."
                )
        elif not _google_ok:
            issues.append(
                "GOOGLE_API_KEY (or GEMINI_API_KEY) is required when GEMINI_ONLY_MODE=true "
                "and OPENROUTER_TRINITY_PRIMARY=false."
            )
    else:
        if not _anthropic_ok and not _google_ok:
            issues.append(
                "Neither ANTHROPIC_API_KEY nor GOOGLE_API_KEY is set (or both are placeholders). "
                "At least one real key is required."
            )

    # ── Price feed keys (warnings, not fatal) ─────────────────────────────────
    if CRYPTOCOMPARE_API_KEY and CRYPTOCOMPARE_API_KEY in _PLACEHOLDER_KEYS:
        issues.append(
            "CRYPTOCOMPARE_API_KEY looks like a placeholder — Tier 2 (CryptoCompare WS) "
            "will be disabled. Get a free key at cryptocompare.com/cryptopian/api-keys"
        )

    # ── Agent weights ─────────────────────────────────────────────────────────
    total_weight = sum(AGENT_WEIGHTS.values())
    if abs(total_weight - 1.0) > 0.001:
        issues.append(f"AGENT_WEIGHTS sum to {total_weight:.3f}, must equal 1.0")

    return issues


if __name__ == "__main__":
    issues = validate_config()
    if issues:
        print("⚠️  Config issues:")
        for i in issues:
            print(f"   • {i}")
    else:
        print("✅ Config valid")
        print(f"   Environment : {KALSHI_ENV}")
        print(f"   Base URL    : {KALSHI_BASE_URL}")
        print(f"   Model       : {GEMINI_FLASH_LITE_MODEL if GEMINI_ONLY_MODE else CLAUDE_MODEL}")
        print(f"   Paper mode  : {PAPER_TRADING}")
        print(f"   Conviction  : {CONVICTION_THRESHOLD} (85%% win-rate target)")
        print(f"   Min Edge    : {MIN_EDGE}")
