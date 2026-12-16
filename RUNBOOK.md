# Kalshi Bot — One-Page Runbook

**Use this when you or someone else runs the bot again.** (Release version: `config.VERSION` in `config.py`.)

---

## Before You Run

| Check | Action |
|-------|--------|
| Only one instance | `pgrep -fl bot.py` → must show **no** `Python ... bot.py` (or only the wrapper). If any bot is running, kill it first. |
| Lock file | `rm -f bot.lock` if you're sure no other instance is running. |
| Mode | Paper = no real money (Haiku, ~$1.50/day). Live = real money (Sonnet, ~$18/day). |
| Credits | Anthropic balance enough for planned run. Enable auto-reload to avoid mid-run stop. |

---

## How to Start

**Paper (recommended first):**
```bash
cd "/path/to/trading-bot"
source venv/bin/activate
python run_paper_24h.py
```
- Runs 24 hours wall-clock, restarts bot if it crashes.
- Uses Haiku. Sends hourly status to Discord.

**Live (real money):**
```bash
python bot.py --trading-money
```
- Confirm banner says **REAL TRADING** and **Sonnet**. Only run after paper validation.

---

## Do

- Run **paper first** for at least 24h (or longer) and review logs/Discord.
- Use **one** process: either `run_paper_24h.py` or a single `bot.py` in one terminal.
- Check **hourly Discord** for balance, cycle count, errors.
- **Morning report** (once per local day, default 08:00 `America/New_York`): operational embed to the same **`DISCORD_WEBHOOK_URL`** — uptime, optional EC2 id, OpenRouter ping, Kalshi USD, Polymarket USDC, map link count. Env: **`MORNING_REPORT_*`**. Smoke-test: `python bot.py --test-morning-report` (requires valid config / preflight).
- **Equity P&L** (Daily / Weekly / Monthly): at each **local** midnight (**`PNL_REPORT_TIMEZONE`**, empty → same as morning), the bot compares total equity (Kalshi + Polymarket) to persisted anchors, appends **`data/pnl_track_book.csv`**, posts a Discord embed, and updates **`data/pnl_state.json`**. Env: **`PNL_REPORT_ENABLED`**. Smoke-test: `python bot.py --test-pnl-alerts` (fake trade fill + realized close + three period CSV rows + embeds).
- **Balance fail-safe:** if live Kalshi balance returns `$0.00` unexpectedly, bot sizing and P&L reporting can reuse cached equity from `data/pnl_state.json` (when > `$100`) to avoid false `$0` dashboards and micro-sized trades.
- **Per-fill Discord:** Kalshi/Polymarket fills use **`notify_trade_fill_discord`**; sells that close FIFO-matched lots emit **`notify_trade_closed_discord`**. State: **`data/kalshi_position_lots.json`** (Kalshi-only cost basis).
- **Kill before restart:** `pkill -f bot.py` or `kill <PID>` then remove `bot.lock` if needed.
- Keep **Anthropic auto-reload** on so the bot doesn’t stop when credits hit zero.

---

## Market categories (optional `.env`)

- **`ALLOWED_CATEGORIES`** — if unset, defaults to Crypto, Sports, Politics, Economics, Mentions, Companies (matched to Kalshi `market.category`). Set **`ALLOWED_CATEGORIES=`** with no value to disable that gate and scan all categories (spread/OI/horizon filters still apply).
- **`SCAN_CRYPTO_UNDERLYINGS_ONLY=true`** — legacy mode; restricts the pre-scan to BTC/ETH/SOL-style markets only. Default is off.

## Polymarket cross-venue arb

- Early each cycle, the bot can probe **Kalshi vs Polymarket CLOB** lock-ins when **`POLY_ARB_ENABLED=true`**. **`POLY_ARB_SIMULATION_MODE=true`** (default) only prints **`[ARBITRAGE FOUND]`** — no orders. With **`POLY_ARB_SIMULATION_MODE=false`**, **`PAPER_TRADING=false`**, and Polymarket L2 keys set, the first lock-in per cycle runs **`[LIVE ARBITRAGE EXECUTED]`**: parallel Kalshi limit buy + Polymarket FOK market buy (**`POLY_ARB_LIVE_LEG_USD`** per Poly leg, default **$2**). Verify Kalshi cash and Polymarket USDC before relying on it. Pin exact matches with **`data/polymarket_kalshi_map.json`** (see **`data/polymarket_kalshi_map.json.example`**); heuristic search is best-effort only.
- **Queue:** Top markets are taken from **Tier 0+1** first; if both are empty, from a capped **Tier 2+3** pool so the phase still runs on hosts with only weekly/daily names.
- **Map file:** Build or extend **`data/polymarket_kalshi_map.json`** interactively: `venv/bin/python scripts/map_builder.py` (default: **`series_ticker`** for `KXBTC` / `KXETH` / `KXSOL` / `KXDOGE` — **no** `category` param; optional `--full-scan` for all open markets + strict whitelist). Parlay/MVE tickers (`KXMVE*`) and multi-leg titles are filtered like the main bot (see **`market_filters.py`**).
- **Verify after deploy:** `pm2 logs kalshibot-live --lines 120 --nostream | grep cross-venue` — expect **`PHASE 0 (cross-venue): scanning top N`** or **`skip — no Kalshi candidates`** once per cycle after the dashboard. From your Mac, **`aws-logs`** **`tail -f`** (streams until Ctrl+C); **`aws-logs -n`** = last 120 lines only. Repo **`pm2-*.log`** first, else **one** **`~/.pm2/logs`** out + err. A typical **`~/.zshrc`** **`AWS Logs`** runs **`aws-logs`** (live). See **`scripts/ec2_shell_aliases.example.sh`** + **`deploy.local.env`**.
- On boot, look for **`Kalshi↔Polymarket map: N explicit ticker mapping(s) loaded`** (or no line at DEBUG if the JSON is empty).

## Gemini quota vs OpenRouter

- If **Gemini** fails pre-flight (e.g. **429**) but **`OPENROUTER_API_KEY`** is valid, the bot **still starts** and uses **OpenRouter for Eye + Brain** until the hourly Gemini health probe succeeds. Ensure **`OPENROUTER_API_KEY`** is set on EC2. **`GET /health`** → **`failover.gemini_stack_degraded`** shows when this mode is active.
- If pre-flight shows **OpenRouter** **404** (“No endpoints found” for the scout model), set **`OPENROUTER_OR_EYE`** to a current OpenRouter slug (default in `config.py` is **`google/gemini-2.0-flash-001`**; **`google/gemini-flash-1.5-8b`** was removed from OpenRouter).

## Don’t

- Don’t run **live** until you’re comfortable with paper behavior and cost.
- Don’t start a **second** bot (new terminal, new `run_paper_24h.py`) while one is already running.
- Don’t set `CLAUDE_MODEL` in `.env` unless you want to override (paper → Haiku, live → Sonnet is automatic).
- Don’t **ignore** “already running” or lock errors; they mean another instance is active.
- Don’t assume **news-confirmed** means the market is safe; crypto price markets never use news.

---

## If Something’s Wrong

| Symptom | Action |
|---------|--------|
| Bot won’t start / “already running” | `pkill -f bot.py`, `rm -f bot.lock`, then start again. |
| API cost much higher than ~$1.50/day (paper) | Ensure only one process; confirm log shows `Model: claude-haiku-4-5`. |
| Want to stop | Ctrl+C in the terminal running the bot (or `run_paper_24h.py`). Then `pkill -f bot.py` if needed. |

---

## Ghosts in the Machine (Stability)

If you see these patterns:

- `Gemini quota/429` or OpenRouter failover lines in `bot.log`
  - Normal resilience: the bot rotates to OpenRouter or backup models per `config`. Check API keys and quotas on Google AI / OpenRouter dashboards.

- `WebSocket ... 404 Not Found` then REST fallback (no Kalshi WSS)
  - The bot continues on **REST polling**; RiskGuard does **not** flatline on WSS silence in that mode. Successful trading cycles do **not** count as consecutive “WS failures” toward PM2 restart.
  - Manual `stream.reconnect()` still forces a REST re-auth before opening a new socket.
  - Other panics (e.g. flash crash with `AUTO_PANIC_ENABLED=true`) still exit so **PM2** can **restart** (~10s delay per `ecosystem.config.js`). Panic cancel RPCs are throttled (sleep after every 5 cancels) to avoid 429 cascades.

- Want “Never-Polling” mode (crash instead of REST trading)
  - Set **`WSS_NEVER_POLLING_MODE=true`** (and optionally tune **`WSS_RECONNECT_DEADLINE_SECONDS`**, default 5s).
  - If WSS can’t reconnect within the deadline (or hard-fails 403/404), the process **exits** so **PM2 restarts** it.

- **Dublin migration:** **`./scripts/MIGRATION_FINAL.sh`** (dry-run) then **`./scripts/MIGRATION_FINAL.sh --execute`** (**LIVE** / **`kalshibot-live`**) or **`./scripts/MIGRATION_FINAL.sh --execute --paper`** after configuring **`scripts/migration.local.env`**. Aligns with SKILL.md Section 4 (local **`data/`** + **`pnl_track_book`** snapshot; Dublin **`data/pnl_*`** not clobbered if already present).

- **Scout API check:** **`~/kalshi-bot`** exists only **on EC2** after deploy — on your **Mac**, `cd ~/kalshi-bot` fails; use your clone path (e.g. **`cd "$HOME/Desktop/Claude/Trading bot"`**) then **`./scripts/run_test_scout.sh`**, or run **`aws-scout`** from the Mac. On the **server:** **`cd ~/kalshi-bot && ./scripts/run_test_scout.sh`**. Needs **`.env`** with **`OPENROUTER_API_KEY`** (Phase0 probe via OpenRouter; optional direct Gemini for hybrid). Do not run **`ssh -i …pem`** *from* the instance — the key stays on the laptop.

- Kalshi WSS **DNS** failures (`nodename nor servname`, `socket.gaierror`) on EC2
  - Default **`.env`** / `config`: **`KALSHI_WSS_URL`** follows **`KALSHI_ENV`** — prod **`wss://api.elections.kalshi.com/trade-api/ws/v2`** (Kalshi docs; resolves on EC2).
  - Temporary override: on the server, run **`scripts/kalshi_dns_hosts_emergency.sh`** (or `dig … @8.8.8.8`), verify the A record, then append one line per host to **`/etc/hosts`** with `sudo`. Remove when VPC DNS is fixed.

---

## After a Run

- **Paper:** `python -c "from database import TradeDB; TradeDB().print_summary()"` for trade counts and PnL.
- **Decide:** If paper looks good (no bad orders, sensible skips), consider live with small size. If not, keep paper-only or stop.

---

*Keep this runbook next to the repo so anyone running the bot follows the same rules.*
