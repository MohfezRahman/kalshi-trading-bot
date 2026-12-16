# KalshiBot

**Runtime version:** `config.VERSION` / `config.__version__` (currently **4.9.0-MASTER-AUTO**).  
The **v2** label below refers to the **post–March 14, 2026 incident** redesign (safety, paper-first, docs); release tags evolve in `config.py` and `CHANGELOG.md`.

An AI-powered prediction market trading bot for [Kalshi](https://kalshi.com).  
Five independent agents analyze every market in parallel, reach a weighted consensus, and size positions with the Kelly Criterion.  
**Paper-first by default. Live trading requires explicit opt-in after validation.**

---

## Table of Contents

1. [The March 14th Incident — Lessons Learned](#the-march-14th-incident--lessons-learned)
2. [Architecture Overview](#architecture-overview)
3. [Tiered Price Feed](#tiered-price-feed)
4. [Safety Protocols](#safety-protocols)
5. [Risk Management System](#risk-management-system)
6. [The Five Agents](#the-five-agents)
7. [Quick Start](#quick-start)
8. [Key Parameters](#key-parameters)
9. [File Reference](#file-reference)
10. [Performance Monitoring](#performance-monitoring)
11. [Security](#security)

---

## The March 14th Incident — Lessons Learned

> **"A $42.91 loss in a single trade taught more about system design than months of profitable paper trading."**

### What Happened

At **00:12 AM on March 14, 2026**, the v1 bot was running in live mode with a $73.38 balance.

The news confirmation system fetched a headline:
> *"BitFuFu to Report Full Year 2025 Financial Results on March 20, 2026"*

It matched this to the market: **`KXETHD-26MAR2017-T2819.99`** — *"Will ETH daily high exceed $2,819.99?"*

The match succeeded because:
1. Both the headline and the market mentioned **"March 20, 2026"**
2. BitFuFu is a crypto mining company, so **"ethereum"** appeared in related content
3. The news system responded to this false positive by hardcoding the score to **`0.99`**
4. A score of `0.99` unlocked the **"news aggression"** mode — which bypassed the cheap-shot filter and used 20% of the chest
5. ETH was trading at **$2,078**. The strike required a **35.7% rally in 6 days**. The actual probability was **≈0.3%**
6. The bot placed a **295-contract order at 2¢ per contract**

**Balance: $73.38 → $30.47 (-$42.91, -58.5% in one trade)**

The emergency v2 patch was deployed by 9 AM the same morning.

---

### Root Cause Analysis

Five independent failure modes had to align simultaneously for the incident to occur. Each one alone would have been benign; together they were catastrophic.

| # | Failure | v1 Behaviour | v2 Fix |
|---|---------|-------------|--------|
| 1 | **No live crypto price context** | AI had no knowledge of current ETH price. Prompted blindly with "Will ETH exceed $2,819?" | Real-time price + strike distance + log-normal probability injected into every crypto prompt |
| 2 | **News system had no crypto guard** | Any crypto-adjacent headline could confirm a crypto *price* market | Hard block: all `KXBTCD`, `KXETHD`, `KXBTCMAX`, `KXSOLMAX`, `KXXRP`, `KXDOGE` tickers are immune to news confirmation |
| 3 | **Date tokens in subject matching** | "march 20", "2026" were included in subject tokens → matched BitFuFu's earnings date | All date, year, time-of-day, and timezone tokens excluded from subject matching |
| 4 | **Score hardcoded to 0.99** | Any news match overwrote the consensus score entirely | Score boost: `min(0.90, old_score + 0.10)` — calibrated +10% delta, never overwrites |
| 5 | **Cheap-shot filter was dollar-based** | `cost > $2.00` cap: 295 × 2¢ = $5.90 slipped through via the news bypass | Hard cap: **5 contracts maximum** when price < 10¢, no exceptions, no bypass |

---

### Lessons Learned

**1. Quantitative context beats qualitative reasoning**  
The AI had no price data. It was asked "Will ETH hit $2,819?" without knowing ETH was at $2,078. A statistical model (log-normal, 35% annualized vol, 6 days to expiry) would have returned P≈0.3% before any AI call was made. *Lesson: ground every prediction in numbers first, LLMs second.*

**2. News confirmation is a liability for price markets**  
News articles do not move Kalshi resolution prices. A BitFuFu earnings announcement is irrelevant to whether ETH will rally 36% in six days. Prediction markets about *prices* should never be subject to news confirmation — only event markets (elections, policy decisions) benefit from news signals.

**3. Bypass mechanisms are the most dangerous code**  
The "news aggression" path existed to place larger bets when news confirmed a signal. It bypassed both the cheap-shot filter and the balance cap. A bypass that can be triggered by a false positive is a vulnerability. *Lesson: no bypass mode can override per-contract hard caps.*

**4. Token-level bugs in string matching have real dollar costs**  
Including "march", "20", "2026" in subject tokens caused a date coincidence to look like topical relevance. The fix — stripping all date/time/year tokens before matching — is two lines of code. The cost of not having it was $42.91.

**5. Dollar-based caps fail at extreme contract counts**  
A `$2.00` cost cap sounds conservative. At 2¢ per contract it allows 100 contracts. A per-contract cap at extreme prices (< 10¢) is breach-proof regardless of how many bypass paths exist.

**6. Agents that echo market prices provide zero signal**  
v1's `RiskAgent` and `ArbitrageAgent` returned `mid_price / 100` as their probability estimate. They held 30% combined agent weight, effectively anchoring 30% of the consensus to the market's own implied probability — exactly what you're trying to beat.

---

## Architecture Overview

```
┌─────────────────────────────────────────────────────────────────┐
│                         KalshiBot                             │
│                                                                 │
│  ┌─────────────┐    ┌──────────────┐    ┌───────────────────┐  │
│  │ Price Feed  │    │ Market Scan  │    │   Safety Guards   │  │
│  │  (3 tiers)  │───▶│  & Filter   │───▶│  (6 kill paths)   │  │
│  └─────────────┘    └──────────────┘    └─────────┬─────────┘  │
│                                                   │            │
│  ┌────────────────────────────────────────────────▼──────────┐ │
│  │                  5 AI Agents (parallel)                    │ │
│  │  Forecasting(40%) + Sentiment(25%) + Risk(15%)            │ │
│  │  + Arbitrage(15%) + Secondary(5%)                         │ │
│  └────────────────────────────┬───────────────────────────────┘ │
│                               │                                 │
│  ┌────────────────────────────▼───────────────────────────────┐ │
│  │  Consensus Engine → Statistical Pre-filter → Kelly Sizer  │ │
│  └────────────────────────────┬───────────────────────────────┘ │
│                               │                                 │
│              ┌────────────────▼────────────────┐               │
│              │  Execute (paper or live) → DB    │               │
│              └─────────────────────────────────┘               │
└─────────────────────────────────────────────────────────────────┘
```

### Tiered Market Evaluation

Every market is bucketed by time-to-close before AI evaluation:

| Tier | Markets | AI Eval Cap | Special Behaviour |
|------|---------|-------------|-------------------|
| **0** | UPDOWN 15-min scalps, < 4h to close | 5 per cycle | Quick-mode prompt; 2-min freshness filter |
| **1** | < 24h to close | 10 per cycle | RTI distance check; KXBTCD/KXETHD included |
| **2** | < 48h to close | 15 per cycle | Full 5-agent evaluation |
| **3** | < 365d to close | 25 per cycle | Weekly/long-term; statistical pre-filter dominant |

---

## Tiered Price Feed

`price_feed.py` — new in v2. v1 had a single CoinGecko REST call with a 90-second cache. This caused all crypto AI prompts to run without knowledge of the current price.

v2 implements a **three-tier live feed** with automatic failover and recovery:

```
Tier 1 ─── Binance WebSocket (primary)
           wss://stream.binance.com — @bookTicker stream
           Latency: sub-millisecond | Cost: free | Auth: none
                │
                │ fails (HTTP 451, network drop, 2s silence)
                ▼
Tier 2 ─── CryptoCompare WebSocket (fallback)
           wss://streamer.cryptocompare.com — CCCAGG TYPE 5
           Latency: ~1s | Cost: free API key | Auth: CRYPTOCOMPARE_API_KEY
                │
                │ fails (no key, connection error, 2s silence)
                ▼
Tier 3 ─── CoinGecko REST (final fallback)
           https://api.coingecko.com/api/v3/simple/price
           Latency: 30s poll | Cost: free / Demo key | Auth: optional
```

**Health monitor** checks the active feed every **100ms**. If the active feed is `FAILED` or `STALE` (no tick for 2 seconds), it automatically starts and promotes the next tier — typically within **100–200ms** of failure detection.

**Auto-recovery** probes Tier 1 every 30 seconds while on a lower tier. If Tier 1 becomes healthy within 5 seconds, it is promoted back and the lower tier is stopped.

**All three tiers produce identical output:**
```python
PriceTick(symbol="BTC", price=72088.50, bid=72087.99, ask=72089.01,
          source="Binance_WS", timestamp_ms=1710000000000)
```

### Configuring the Price Feed

Add to `.env`:

```bash
# Tier 2 — free key at cryptocompare.com/cryptopian/api-keys
CRYPTOCOMPARE_API_KEY=your_key_here

# Tier 3 — optional Demo key at coingecko.com/en/api (10k req/month)
COINGECKO_DEMO_API_KEY=your_key_here

# How often to poll CoinGecko REST (seconds, default: 30)
PRICE_FEED_POLL_INTERVAL=30
```

Without a CryptoCompare key, the bot skips Tier 2 and fails over directly from Binance WS to CoinGecko REST. If Tier 2 starts without a valid key (misconfiguration), that tier is marked **FAILED**, logs **CRITICAL**, and **`PriceFeedManager`** failovers without tearing down the main asyncio loop.

---

## Safety Protocols

Six independent kill paths protect capital. Any one can halt the bot without affecting the others.

### 1. Statistical Pre-filter (before any AI call)

For every crypto price market, the bot computes:
- Current spot price from the live feed
- Distance to strike as a percentage
- Log-normal probability of hitting the strike before expiry (85% annualized vol, GBM model)

If `|model_probability - implied_probability| < MIN_EDGE` (15%), **no AI call is made and the market is skipped**. This eliminates ~80% of crypto market evaluations before they reach an LLM.

*Example: `KXETHD-T2819.99`, ETH at $2,078 → model P = 0.3%, market implied = 2% → edge = 1.7% < 15% → SKIP*

### 2. News Confirmation Hard Block

News confirmation is **disabled** for all crypto price markets. Affected ticker prefixes:

```
KXBTCD, KXETHD, KXBTCMAX, KXBTCMIN, KXSOLMAX,
KXXRP, KXDOGE, KXBTCRESERVE, KXBTCMAXMON, KXBTCMINMON
```

For eligible event markets (politics, economics), the confirmation system:
- Strips all date/time/year/numeric tokens from subject matching before comparison
- Boosts score by at most `+0.10`, capped at `0.90` — never overwrites
- Requires a second AI call (`_check_news_relevance`) to confirm a direct causal link
- **News confirmation never unlocks aggressive contract sizing**

### 3. Cheap-Shot Hard Cap

```
If price < 10¢ → maximum 5 contracts, no exceptions
```

This is a per-contract limit that cannot be bypassed by any score or news confirmation. At 2¢ per contract, this limits exposure to **$0.10 maximum** regardless of any other signal.

### 4. Daily Loss Kill-Switch

```
MAX_DAILY_LOSS_CENTS = 5000  ($50/day)
```

If realized PnL for the current calendar day falls below -$50, the bot logs an error and halts. Restart is manual and intentional.

### 5. Drawdown Kill-Switch

```
MAX_DRAWDOWN_PCT = 0.20  (20% of seed capital)
```

Tracked on **total equity** (cash + unrealized PnL of open positions), not just cash balance. The seed capital ratchets up when equity exceeds the previous high, and resets weekly (ISO week). On breach: all open orders are cancelled before the bot stops.

### 6. Kill-Switch File

Create the file `kill_switch.txt` in the bot directory at any time. The bot detects it on the next cycle and stops gracefully.

```bash
touch kill_switch.txt   # halt at next cycle
rm kill_switch.txt      # re-arm for next run
```

---

## Risk Management System

### Kelly Criterion Position Sizing

Position size uses fractional Kelly:

```
kelly = (win_prob - implied_prob) / (1 - implied_prob)
contracts = floor(balance × KELLY_FRACTION × kelly / price_cents)
```

Capped at `MAX_POSITION_PCT` (10% of bankroll) and `MAX_CONTRACTS` (5) per trade.

**Edge calculation for NO trades** (fixed in v2):
```python
# v1 (WRONG): abs(consensus_score - no_implied)   → underestimated NO edge
# v2 (CORRECT): p_win = 1 - consensus_score for NO side
p_win = consensus_score if side == "yes" else (1.0 - consensus_score)
edge = abs(p_win - implied_prob)
```

### Portfolio Partitioning

| Allocation | Fraction | Purpose |
|-----------|----------|---------|
| Crypto chest | 80% | BTC/ETH/SOL/XRP/DOGE price markets |
| Traditional | 20% | Politics, economics, sports |
| UPDOWN reserve | 30% of crypto | Ring-fenced for 15-min UPDOWN scalps |

Series concentration cap: **25% maximum** of balance per event series prefix (e.g. all `KXBTCD-*` markets combined).

### Consecutive Loss Cool-down

Two consecutive losses trigger a **60-minute trading pause**. The pause is logged to Discord. Manual restart is not required — the bot resumes automatically after the cool-down.

### Signal Caching

Evaluated markets are cached for **5 minutes** if the mid-price moves less than 2¢. This prevents redundant LLM calls on stable markets and reduces AI cost by ~40% during normal operation.

---

## The Five Agents

Each agent independently produces a probability estimate (0.0–1.0) and a confidence score. The weighted consensus drives the trade decision.

| Agent | Weight | v1 → v2 Change |
|-------|--------|----------------|
| **ForecastingAgent** | 40% | Unchanged — fundamental analysis, base-rate probability |
| **SentimentAgent** | 25% | Unchanged — news sentiment and narrative |
| **RiskAgent** | 15% | **Rewritten** — v1 echoed `mid/100`; v2 computes spread quality + distance-from-50 penalty + orderbook imbalance |
| **ArbitrageAgent** | 15% | **Rewritten** — v1 echoed `mid/100`; v2 computes `implied_sum` efficiency + liquidity + depth-weighted orderbook |
| **SecondaryAgent** | 5% | Unchanged — independent cross-check with no price anchoring |

Agents run **concurrently** via `asyncio.gather` (v1 ran them serially, adding ~3s of latency per evaluation).

### Real-Time Crypto Context

For every crypto price market, agents receive a context block before their prompt:

```
Current ETH price : $2,078.67
Market strike     : $2,819.99
Strike is         : 35.7% ABOVE current price
Days to expiry    : 6.0
Statistical model : log-normal, 85% annualized vol
P(price > strike) : ≈ 0.3%
```

This context is generated by the live `PriceFeedManager` (sub-second latency) with fallback to the REST cache.

---

## Quick Start

### Prerequisites

- Python 3.11+
- A [Kalshi](https://kalshi.com) account with API access
- An [Anthropic API key](https://console.anthropic.com) (Claude Haiku/Sonnet)
- Optional: [Google AI key](https://ai.google.dev) for Gemini fallback

### 1. Clone and install

```bash
git clone <repo>
cd "Trading bot"
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
```

> **macOS note:** The system command is always `python3`, never `python`.  
> After `source venv/bin/activate` you can use `python` inside that shell session.  
> For one-off commands without activating, prefix with `venv/bin/python`.

### 2. Generate RSA key pair

```bash
openssl genrsa -out kalshi_private_key.pem 2048
openssl rsa -in kalshi_private_key.pem -pubout -out kalshi_public_key.pem
```

Upload `kalshi_public_key.pem` to **Kalshi → Settings → API Keys** and save the Key ID.

### 3. Configure environment

```bash
cp .env.template .env   # or edit .env directly
```

Minimum required entries:

```bash
KALSHI_API_KEY_ID=your-key-id
KALSHI_PRIVATE_KEY_PATH=kalshi_private_key.pem
KALSHI_ENV=prod                    # or demo for sandbox
ANTHROPIC_API_KEY=sk-ant-...
PAPER_TRADING=true                 # always start in paper mode

# Price feed (Tier 2 — strongly recommended)
CRYPTOCOMPARE_API_KEY=your_cc_key
```

### 4. Run tests

```bash
venv/bin/python -m pytest tests/ -v
# Expected: 183 passed
```

### 5. Paper trading (recommended first step)

24-hour supervised run with auto-restart and hourly Discord heartbeat:

```bash
venv/bin/python run_paper_24h.py
```

Shorter warm-up with automatic performance gate (recommended before going live):

```bash
venv/bin/python run_paper_24h.py --hours 4 --verify
# exit 0 → performance gate passed, safe to consider live
# exit 2 → gate failed, check trades.db before proceeding
```

Single process until `Ctrl+C`:

```bash
venv/bin/python bot.py --trading-paper
```

Uses **Claude Haiku** (~$1.50/day). All signals and orders written to `trades.db`.

### 6. Go live — after validation only

Read [RUNBOOK.md](RUNBOOK.md) first. Then:

```bash
venv/bin/python bot.py --trading-money
```

The bot prints a **"REAL TRADING"** banner and switches to **Claude Sonnet** automatically.

### EC2: one-command deploy (local → server)

**Cursor edits are only on your Mac until you sync.** Use the bundled script (pytest → rsync → remote `pip` → PM2):

1. Copy `deploy.local.env.example` to **`deploy.local.env`** (gitignored) and set **`REMOTE_IP`**, **`REMOTE_KEY`** to your real EC2 address and `.pem` path (same values you use for SSH; avoid `~` inside double quotes in **`REMOTE_KEY`** if you expand manually).
2. From the repo root:

```bash
./scripts/deploy_live.sh
```

See [DEPLOYMENT_GUIDE.md](DEPLOYMENT_GUIDE.md). Optional: **`aws-*`** helpers ([`scripts/ec2_shell_aliases.example.sh`](scripts/ec2_shell_aliases.example.sh)) — export **`AWS_REPO`** (repo root), then `source` with a **quoted path** if the folder has a space. Quick **zsh** setup: copy lines from [`scripts/zshrc.aws_snippet.zsh`](scripts/zshrc.aws_snippet.zsh). **`aws-deploy`** runs **`./scripts/deploy_live.sh`**. **`aws-ssh`**, **`aws-restart`** (remote **`bash -ls`**, **`pm2 restart --update-env`**, then **`pm2 start … --only`** if restart fails), **`aws-sentry`**, **`aws-logs`**, **`aws-scout`**: if **`deploy.local.env`** exists under **`AWS_REPO`**, **`AWS_SSH_HOST`** / **`AWS_SSH_KEY`** are filled from **`REMOTE_*`** when unset. Legacy **`KB_REPO`** / **`KB_SSH_*`** still work as fallbacks. For PM2 on the server: `pm2 logs kalshibot-live --lines 30 --nostream`, or **`~/kalshi-bot/pm2-out.log`** / **`pm2-err.log`** (see **`ecosystem.config.js`**). Local **`aws-logs -n`** tails repo **`pm2-*.log`** first, then at most **one** stdout + **one** stderr under **`~/.pm2/logs`** (not every rotated archive); **`aws-logs`** **`tail -f`** the same pair.

### Region migration (e.g. us-east-1 → eu-west-2 Dublin)

**`scripts/MIGRATION_FINAL.sh`** automates a **P&L-safe** cutover (SKILL.md Section 4): it backs up **`data/`** (and **`pnl_track_book_*.csv`**) under **`.migration_backups/`**, **rsync** to Dublin with **dry-run by default** (`--execute` for real sync), **`scp`** **`.env`** + PEM after sync, **AL2023** **dnf** **Node/npm/pm2** + **`kalshi_dns_hosts_emergency.sh apply`**, **excludes** existing **`data/pnl_track_book.csv`** / **`data/pnl_state.json`** on the **destination** so they are not overwritten, and excludes **`venv/`**, **`.git/`**, **`__pycache__/`**, **`bot.log`**. **`--execute`** starts **`kalshibot-live`** (LIVE) and **requires** a non-empty **`OPENROUTER_API_KEY`** in repo **`.env`** for **`scripts/test_scout.py`** (Phase0 via **`OPENROUTER_PHASE0_SCOUT_MODEL`**); use **`--execute --paper`** for **`kalshibot`** only. Copy **`scripts/migration.local.env.example`** → **`scripts/migration.local.env`**. See **`RUNBOOK.md`** / **`CHANGELOG.md`** for details.

---

## Key Parameters

All tunable via `.env`. Defaults are conservative. Non-numeric or unparseable numeric values fall back to the built-in defaults (import never fails on a bad string). Tiered order-dollar ladder (`TIER_ORDER_SIZE_*`), OpenRouter spend defaults (`OPENROUTER_SPEND_DEFAULT_*`), crypto GBM sigma (`CRYPTO_GBM_SIGMA_ANNUAL`), and httpx timeouts (`HTTP_TIMEOUT_SECONDS`, `HTTP_CONNECT_TIMEOUT_SECONDS`) are defined in `config.py`. **OpenRouter-only (no direct Google Gemini API):** set **`OPENROUTER_API_KEY`**, **`OPENROUTER_TRINITY_PRIMARY=true`**, **`GEMINI_ONLY_MODE=true`**, and leave **`GOOGLE_API_KEY`** unset; configure **`OPENROUTER_OR_EYE`** / **`OPENROUTER_OR_SNIPER`** / **`OPENROUTER_OR_QUANT`** with OpenRouter model slugs. **Morning report:** **`MORNING_REPORT_ENABLED`**, **`MORNING_REPORT_HOUR_LOCAL`** (0–23), **`MORNING_REPORT_TIMEZONE`** (IANA, e.g. `America/New_York`); same **`DISCORD_WEBHOOK_URL`** as other alerts. Test: `venv/bin/python bot.py --test-morning-report` (after valid `.env`). **Equity P&L (Daily / Weekly / Monthly):** **`PNL_REPORT_ENABLED`**, **`PNL_REPORT_TIMEZONE`** (empty → same as morning); persists **`data/pnl_state.json`** and appends **`data/pnl_track_book.csv`**; Discord embed at each local midnight via **`notify_pnl_report_discord`**. Test: `venv/bin/python bot.py --test-pnl-alerts` (fake fill + fake realized close + three period CSV rows).

### Thresholds (raised in v2 after incident)

| Parameter | Default | v1 Value | Notes |
|-----------|---------|----------|-------|
| `MIN_EDGE` | `0.15` | — | 15% minimum edge for standard markets |
| `MIN_EDGE_TIER01` | `0.12` | `0.05` | Raised — was causing marginal Tier 0/1 trades |
| `MIN_MARKET_PRICE` | `8` | `5` | Raised — sub-8¢ = extreme long shots |
| `MAX_MARKET_PRICE` | `88` | `90` | Lowered — sub-12¢ NO cost is equally poor |
| `RTI_BYPASS_CONVICTION_TIER01` | `0.82` | `0.75` | Raised — only high-conviction skips RTI |
| `CONVICTION_THRESHOLD` | `0.90` | — | New — 85% win-rate target |

### Scout/Brain Routing (Sentinel-X V2)
When `SCOUT_BRAIN_ROUTING_ENABLED=true`, the bot uses `model_router.py` to orchestrate dual-tier evaluation:
- Phase 0 Scout uses **`GEMINI_SNIPER_MODEL`** on direct Gemini when **`GOOGLE_API_KEY`** is set; otherwise **`OPENROUTER_PHASE0_SCOUT_MODEL`** on OpenRouter (**`max_tokens`** capped by **`GEMINI_SCOUT_MAX_OUTPUT_TOKENS`**, default 64). Escalates to Brain when Scout conviction >= `SCOUT_THRESHOLD`. Logs **`[MODEL_ROUTER] Phase0 Scout SUCCESS`** when the scout returns a score. If the primary Gemini sniper fails, one retry uses **`GEMINI_SNIPER_FALLBACK_MODEL`** (then OpenRouter if configured). **`google-genai>=1.0`** is required for Gemini paths (see `requirements.txt`).
- Fast-path Scout (lower latency, bypass OpenRouter): set **`SCOUT_FASTPATH_PROVIDER=anthropic`** (or `google`) and optionally **`SCOUT_BYPASS_OPENROUTER=true`** to prevent Phase0 Scout from falling back to OpenRouter. For Anthropic, set **`ANTHROPIC_API_KEY`** and optionally **`ANTHROPIC_SCOUT_MODEL`** (defaults to the paper model).
- Phase 2 Brain uses Gemini 3 Flash (configurable via `GEMINI_3_FLASH_MODEL`) with DeepSeek fallback when Gemini is unavailable
- **Kalshi WSS:** **`KALSHI_WSS_URL`** defaults by **`KALSHI_ENV`** to `wss://api.elections.kalshi.com/trade-api/ws/v2` (prod) or `wss://demo-api.kalshi.co/trade-api/ws/v2` (demo). Emergency EC2 fix: `scripts/kalshi_dns_hosts_emergency.sh` ( **`api.elections.kalshi.com`** ).
- WSS Never-Polling mode (PM2 restart on WS failure): set **`WSS_NEVER_POLLING_MODE=true`** to crash the process if WSS can’t reconnect within **`WSS_RECONNECT_DEADLINE_SECONDS`** (default 5s). This prevents “REST-only trading” after WSS failure.

### Position Sizing

| Parameter | Default | Notes |
|-----------|---------|-------|
| `KELLY_FRACTION` | `0.25` | Quarter-Kelly — start conservative |
| `MAX_POSITION_PCT` | `0.10` | Max 10% of bankroll per trade |
| `MAX_CONTRACTS` | `5` | Hard cap on contracts per order |

### Safety Limits

| Parameter | Default | Notes |
|-----------|---------|-------|
| `MAX_DAILY_LOSS_CENTS` | `5000` | Halt if down $50 today |
| `MAX_DRAWDOWN_PCT` | `0.20` | Halt at 20% drawdown from seed |
| `MIN_BALANCE_CENTS` | `1000` | Halt if total balance < $10 |
| `KILL_SWITCH_FILE` | `kill_switch.txt` | Create to halt immediately |
| `MAX_OPEN_POSITIONS` | `40` | Max concurrent open positions |
| `MAX_SINGLE_ORDER_USD` | `15.00` | Live-only “Max Pain” guard: block if `size * price / 100` exceeds this (alias: `MAX_BET_SIZE_USD`) |

If live Kalshi cash briefly reports `$0.00`, the bot now falls back to cached last-known-good equity in `data/pnl_state.json` (when > `$100`) for that cycle so sizing does not collapse to penny clips.

### Polymarket CLOB (cross-venue arb, Phase 0)

| Parameter | Default | Notes |
|-----------|---------|-------|
| `POLY_CLOB_HOST` | `https://clob.polymarket.com` | CLOB API base |
| `POLY_GAMMA_HOST` | `https://gamma-api.polymarket.com` | Market discovery (search / slug) |
| `POLY_CHAIN_ID` | `137` | Polygon (Polymarket CLOB) |
| `POLY_API_KEY` / `POLY_API_SECRET` / `POLY_API_PASSPHRASE` | — | L2 API credentials for `ClobClient` |
| `POLY_PRIVATE_KEY` / `POLY_ADDRESS` | — | Signer + funder (EOA) |
| `POLY_ARB_ENABLED` | `true` | Disable entire cross-venue phase when `false` |
| `POLY_ARB_SIMULATION_MODE` | `true` | `false` + live mode (`PAPER_TRADING=false`): places Kalshi limit + Polymarket FOK after balance checks |
| `POLY_ARB_LIVE_LEG_USD` | `2.0` | USDC notional per Polymarket leg; Kalshi sized with integer contracts to **≥** this USD (ceil) |
| `POLY_ARB_TOP_KALSHI` | `5` | Top queue markets to probe per cycle |
| `POLY_ARB_MIN_LOCKIN_EDGE` | `0.003` | Min `$1 - cost` per paired share (pre-fees) to alert |
| `POLY_ARB_MATCH_MIN_SCORE` | `0.38` | Fuzzy title match floor without manual map |

The bot ships **`data/polymarket_kalshi_map.json`** (you can start from **`polymarket_kalshi_map.json.example`**) to pin Kalshi tickers to Polymarket slugs or Gamma numeric ids. The file is **loaded into memory at startup**; mapped tickers **never** use text-search fallback for that ticker. To grow the map interactively, run **`venv/bin/python scripts/map_builder.py`**. It **does not** use Kalshi’s **`category`** parameter (often ignored). By default it fetches **`GET /markets?series_ticker=`** for **`KXBTC`**, **`KXETH`**, **`KXSOL`**, **`KXDOGE`** (see **`MAP_BUILDER_CRYPTO_SERIES_TICKERS`** in the script), paginating each series until exhausted, then applies **`market_filters.is_strict_crypto_map_builder_market`** — parlay/MVE and multi-leg rules — and shows the top **`--top`** by volume → pick **1–3** Polymarket matches or **s**kip. Use **`--full-scan`** to paginate **all** open markets (no series filter) and then apply the same strict whitelist (slower; covers other series such as **`KXXRP`** / **`KXBTCD`**). Optional **`--max-pages`** caps pagination (per series in default mode, total pages in **`--full-scan`**).

**Queue source:** Tier **0+1** markets first; if none, the bot uses a capped slice of **Tier 2+3** so the cross-venue phase still logs every cycle on servers without 15m/hourly listings.

### Scan Cadence

| Parameter | Default | Notes |
|-----------|---------|-------|
| `SCAN_INTERVAL_SECONDS` | `60` | Pause between full market scans |
| `CRYPTO_OVERDRIVE_HOURS` | `4` | Switch to overdrive when expiry < 4h |
| `CRYPTO_OVERDRIVE_SLEEP_SECS` | `45` | Max sleep in overdrive mode |

### Market scan universe

| Parameter | Default | Notes |
|-----------|---------|-------|
| `SCAN_CRYPTO_UNDERLYINGS_ONLY` | `false` | When `true`, only BTC/ETH/SOL(weekly) markets enter the scan (legacy). When `false`, the category gate uses `ALLOWED_CATEGORIES`. |
| `ALLOWED_CATEGORIES` | `Crypto,Sports,Politics,Economics,Mentions,Companies` | Comma-separated labels matched against Kalshi’s `market.category` (case-insensitive / flexible substring). If the env var is **unset**, the default list applies. **`ALLOWED_CATEGORIES=`** (empty) disables the gate (all categories). Crypto tickers still pass via `_is_crypto_market` when the list is non-empty. |

---

## File Reference

| File | Purpose |
|------|---------|
| `bot.py` | Main orchestrator — fetch, filter, evaluate, size, execute |
| `price_feed.py` | **New in v2** — Tiered live price feed (Binance WS → CryptoCompare WS → CoinGecko REST) |
| `agents.py` | Five AI agents + consensus engine + crypto context builder |
| `config.py` | All settings from `.env`; paper/live model auto-selection |
| `portfolio.py` | Kelly Criterion sizing + portfolio risk checks |
| `kalshi_api.py` | Async Kalshi REST v2 client (RSA-PSS, HTTP/2, connection pooling) |
| `database.py` | SQLite trade log — signals, orders, outcomes, daily balance |
| `alerts.py` | Discord webhook — trade alerts + hourly status heartbeat |
| `notifier.py` | Discord: arb + morning + **trade fills** + **realized close** + period **P&L** (`DISCORD_WEBHOOK_URL`) |
| `morning_report.py` | Daily operational embed (balances, OpenRouter ping, map count); `MORNING_REPORT_*` in `.env` |
| `pnl_tracker.py` | Daily/Weekly/Monthly equity P&L vs anchors → `data/pnl_track_book.csv` + `data/pnl_state.json`; `PNL_REPORT_*`, `PNL_SOURCE_OF_TRUTH`, `PNL_SANITIZE_TRACK_BOOK` |
| `position_lots.py` | FIFO cost basis for Kalshi fills → `data/kalshi_position_lots.json`; realized P&L on sells |
| `run_paper_24h.py` | **New in v2** — 24h paper supervisor with auto-restart + caffeinate |
| `send_v2_report.py` | **New in v2** — Discord incident postmortem report |
| `tests/test_core.py` | 90 unit/regression tests (all v1 bugs have named regression tests) |
| `tests/test_price_feed.py` | **New in v2** — 93 tests for the tiered price feed module |
| `market_filters.py` | Parlay/MVE ticker + multi-leg title helpers; strict crypto whitelist for `map_builder` |
| `scripts/map_builder.py` | Interactive CLI — `series_ticker` per-series fetch (or `--full-scan`); strict crypto whitelist |
| `RUNBOOK.md` | One-page operator guide — how to start, stop, and not lose money |
| `POST_MORTEM.md` | March 14th incident: timeline, root causes, and all 12 fixes applied |

---

## Performance Monitoring

```bash
# Quick summary (win rate, PnL, trade count)
venv/bin/python -c "from database import TradeDB; d = TradeDB(); print(d.get_performance_summary(days=30))"
```

## Log Rotation (Disk Safety)
`bot.log` is rotated at **UTC midnight** with **7-day retention** and **gzip compression** (rotated files look like `bot.log.2026-03-18.gz`). Older files beyond the safety window are automatically removed.

`pm2-out.log` / `pm2-err.log` are managed by PM2, so install `pm2-logrotate` on the server if you want the same disk capping:

```bash
pm2 install pm2-logrotate
pm2 set pm2-logrotate:compress true
pm2 set pm2-logrotate:max_size 50M
pm2 set pm2-logrotate:retain 10
pm2 conf
```

### Performance Audit (Brain decision latency)
To compare decision latency by `inference_source` in the database (including legacy local rows), run:

```bash
python3 scripts/audit_performance.py
```

# Recent signals with scores
```bash
venv/bin/python -c "
from database import TradeDB
db = TradeDB()
for s in db.get_recent_signals(10):
    print(s['created_at'][:16], s['ticker'], s['action'],
          f\"score={s['consensus_score']:.3f}\")
"
```

# Daily balance history
```bash
venv/bin/python -c "
from database import TradeDB
for row in TradeDB().get_daily_stats(days=7):
    print(row['date'], f\"\${row['balance_cents']/100:.2f}\")
"
```

---

## Test Suite

```bash
# Run all tests (~235 total; `pytest tests/ --collect-only -q` for exact count)
venv/bin/python -m pytest tests/ -v

# Price feed module only
venv/bin/python -m pytest tests/test_price_feed.py -v

# Core logic only
venv/bin/python -m pytest tests/test_core.py -v

# Phase 0 Scout probe — OpenRouter (`OPENROUTER_API_KEY`, optional `OPENROUTER_PHASE0_SCOUT_MODEL`)
# Mac (local repo; `~/kalshi-bot` is EC2-only and will error if you cd there on macOS):
cd "/path/to/Trading bot" && ./scripts/run_test_scout.sh
# EC2 (after ssh ubuntu@…): cd ~/kalshi-bot && ./scripts/run_test_scout.sh
# From Mac, run on server without manual ssh: aws-scout (see scripts/ec2_shell_aliases.example.sh)
```

`tests/test_infrastructure.py` (Sentry health): under `pytest`, Gemini Eye/Brain failures are ignored when **`OPENROUTER_API_KEY`** is a real key (matches OR-primary when Google quota is hit). For strict live probes against every provider, run **`python tests/test_infrastructure.py`**.

Every v1 bug has a dedicated regression test:

| Test Class | Covers |
|-----------|--------|
| `TestEdgeCalculation` | NO-trade edge formula fix |
| `TestNewsSystem` | 6 news confirmation regression tests |
| `TestCheapShotFilter` | 295-contract / 2¢ incident guard |
| `TestThresholds` | All thresholds raised from v1 values |
| `TestCoinGeckoRESTFeed.test_rate_limit_sleep_is_interruptible` | Non-blocking shutdown fix |
| `TestBinanceHandleMethod.test_unknown_symbol_ignored` | Symbol contamination fix |
| `TestModuleSingleton.test_placeholder_key_disables_tier2` | Placeholder API key guard |

---

## Security

- RSA-PSS-SHA256 authentication on every Kalshi API request
- Private key never leaves your machine or enters the code
- All credentials stored in `.env` (excluded from version control)
- `.gitignore` must include `.env`, `*.pem`, `kill_switch.txt`, `trades.db`
- The bot opens **no inbound ports** and makes no webhook registrations
- Secret masking: `security_masker.py` masks `KALSHI_KEY_ID`, `GEMINI_API_KEY`, and `DISCORD_WEBHOOK_URL` in both disk logs and Discord payloads
- Live “Max Pain” execution guard: `MAX_SINGLE_ORDER_USD` aborts over-sized trades and sends a high-priority `⚠️ [SECURITY]` Discord alert
- **Kalshi REST fallback:** if WSS is disabled or unreachable (e.g. 404) and the bot runs on REST, RiskGuard does **not** treat WSS silence as a panic; manual `reconnect()` still re-auths via REST before a new socket
- Panic 429 avoidance: in `flatline_portfolio`, cancels are throttled (sleeps after every 5 cancels) to avoid rate-limit cascades
- **Panic flatline hard exit:** after a full automatic flatline (when `AUTO_PANIC_ENABLED` is true), the process exits with **`os._exit(1)`** so **PM2** treats it as a crash and **auto-restarts** (see `ecosystem.config.js` `restart_delay`). If flatline aborts because positions could not be fetched, it also exits the same way. Rate-limited repeat panics and `AUTO_PANIC_ENABLED=false` do **not** exit.
- **SENTINEL-X:** parallel math Eye (**OpenRouter DeepSeek** + **Gemini Sniper**); if YES probabilities disagree by more than the configured threshold, position size is scaled down. **`MARKET_STATE`** in `bot.py` mirrors Kalshi WSS orderbook updates (ingest-only). Tier **2/3** skip a full Trinity eval unless YES mid moved at least **`SENTINEL_MIN_PRICE_MOVE_PCT`** (default 0.5%) vs the last eval baseline, or a configured price target is crossed — see `config.py` / `CHANGELOG.md`.
- Dependency safety dashboard: `scripts/status_report.py` uses `safety scan` to surface critical vulnerabilities

---

## Important Notes

- **One process at a time.** Running two instances simultaneously causes duplicate orders. Use `kill_switch.txt` to stop a running instance before starting a new one.
- **Never commit `.env` or `kalshi_private_key.pem`.**
- Paper mode uses Haiku (~$1.50/day); live mode auto-upgrades to Sonnet.
- All timestamps are UTC internally; Discord alerts convert to local time.
- Kelly sizing assumes position independence — do not open correlated positions on both sides of the same series.

---

*KalshiBot — Built after a $42.91 lesson. Paper first. Always. Version in `config.py`.*
