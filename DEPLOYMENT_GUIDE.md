# Deployment Guide — Redundant Eyes, Failover Brain, Dashboard & Milestones

Step-by-step commands to deploy from your Mac to EC2 and verify production.

**Rule: always run smoke + regression locally before deploying.** See §0 below.

**Paths:**
- **Local:** `/path/to/trading-bot/`
- **Remote:** `ubuntu@203.0.113.10:~/kalshi-bot/`

---

## 0b. Full region migration (Dublin / eu-west-2)

For a **host-to-host** move with **P&L file preservation** (SKILL.md Section 4), use **`scripts/MIGRATION_FINAL.sh`**: default **`rsync` dry-run**, **`--execute`** for real transfer; requires **`scripts/migration.local.env`** from **`migration.local.env.example`**. **LIVE `--execute`** needs **`PAPER_TRADING=false`** and a **non-empty** **`OPENROUTER_API_KEY=`** in repo **`.env`** (Phase 0 Scout / **`test_scout.py`** uses OpenRouter; optional **`GOOGLE_API_KEY`** still enables direct-Gemini sniper path). It backs up local **`data/`** (plus explicit **`pnl_track_book_*.csv`** snapshot), avoids overwriting Dublin’s existing **`data/pnl_*.csv|json`**, **`scp`**s repo **`.env`** + Kalshi PEM (rsync excludes them), installs **AL2023** **Node/npm/pm2/bind-utils** if missing, runs **`kalshi_dns_hosts_emergency.sh … apply`**, remote **`pip`**, **`test_scout.py`**, **`check_latency.py`** (strict with fallback), then **PM2** **`kalshibot-live`** with **`--update-env`** ( **`start`** + **`restart`** ). Unless **`--paper`** (**`kalshibot`**). See **`README.md`** (Region migration).

## 0. Pre-deploy: run tests (required)

From project root, **before every deploy**:

```bash
python tests/test_infrastructure.py
pytest tests/ --ignore=tests/test_time_horizon_priority.py -v -q
```

- Smoke must show all 6 ✅. Regression must pass (184 tests). Only then run §1–5.

### 0b. Single-command deploy + PM2 nuclear reset (v4.9.0-MASTER-AUTO)

`scripts/deploy_live.sh` runs **pytest**, **TCP 22 preflight** (`nc -vz -w 3`), **rsync** (excludes `.env`, uses `ssh -i "$REMOTE_KEY"`), then SSH:

`pm2 delete all && pm2 flush && pm2 start bot.py --interpreter ./venv/bin/python3 --name kalshibot-live -- --trading-money && pm2 save`

```bash
chmod +x scripts/deploy_live.sh
cp deploy.local.env.example deploy.local.env
# Edit deploy.local.env: set REMOTE_IP, REMOTE_KEY=/path/to/key.pem (and REMOTE_USER if not ubuntu).
./scripts/deploy_live.sh
```

Or one-shot: `export REMOTE_IP=203.0.113.10` (your EC2 public IPv4) then `./scripts/deploy_live.sh`.

**`REMOTE_DEST`:** path **on the server** (Linux), not your Mac. In `deploy.local.env` use **`REMOTE_DEST='~/kalshi-bot'`** (quotes required so `~` is not expanded to `/Users/...` when the file is sourced).

`deploy_live.sh` sets **SSH ConnectTimeout=25s** (no endless hang), **creates `venv` on the server** if missing, runs **`pip install -r requirements.txt`** there, then starts PM2. You do **not** run `cd ~/kalshi-bot` on your Mac for that — only on the server if you SSH in manually.

**Live safety:** on the server `.env`, set `CONFIRM_LIVE_TRADING=true` or `bot.py --trading-money` will exit immediately (`REQUIRE_LIVE_CONFIRM=true` by default).

Copy secrets from **`.env.template`** → server `.env` (never commit `.env`).

---

## 1. Deployment command (local)

From your **local machine**, in a terminal:

```bash
rsync -avz --delete \
  --exclude 'venv/' \
  --exclude '.venv/' \
  --exclude '__pycache__/' \
  --exclude '*.pyc' \
  --exclude '*.db' \
  --exclude 'milestones.json' \
  --exclude '.env' \
  --exclude '*.pem' \
  "/path/to/trading-bot/" \
  ubuntu@203.0.113.10:~/kalshi-bot/
```

- **-avz:** archive, verbose, compress.
- **--delete:** remove files on the server that no longer exist locally (keeps remote in sync).
- Exclusions keep server-only data (venv, DB, milestones, .env, keys) intact.

---

## 2. Server setup (remote)

SSH in and install/refresh dependencies:

```bash
ssh ubuntu@203.0.113.10
```

Then on the **EC2 instance**:

```bash
cd ~/kalshi-bot
source venv/bin/activate
pip install -r requirements.txt
```

### Brain & Eye (v4.9 OpenRouter Trinity + Gemini API siphon)

- **OpenRouter primary** (`OPENROUTER_TRINITY_PRIMARY=true`, default): Scout eye `OPENROUTER_OR_EYE` → Brain uses `OPENROUTER_OR_SNIPER` when edge ≥ `OR_SNIPER_EDGE_MIN` (12%) and `OPENROUTER_OR_QUANT` when edge ≥ `OR_QUANT_EDGE_MIN` (20%). On OpenRouter **402 / 429 / 5xx**, Discord alerts and the same path **siphons** to direct **Gemini** (`GEMINI_EYE_MODEL` / `GEMINI_BRAIN_MODEL`).
- **Gemini siphon / direct (no `-preview` IDs):** defaults `gemini-1.5-flash-8b` for eye + brain (`GEMINI_FLASH_LITE_MODEL` / `GEMINI_BRAIN_MODEL`), emergency `gemini-1.5-flash`.

Set `PRIMARY_LLM=gemini_flash` (default), `OPENROUTER_API_KEY`, and `GOOGLE_API_KEY` (or `GEMINI_API_KEY`) for siphon recovery.

**Budget sentry:** default **`20.0` USD/day** in `config.py` (`DAILY_AI_SPEND_CAP_USD`, OpenRouter + Gemini combined); override via `.env`. When reached, pauses cycles and Discord-alerts until 00:00 UTC (`data/daily_ai_spend.json` tracks `spend_openrouter_usd` + `spend_gemini_usd`). `DailyBudgetMonitor` is wired from `bot.py` using this value.

`PRIMARY_LLM=ollama` is **deprecated** and is treated as `gemini_flash`.

#### Max-Pain Guard ($25)
To prevent a runaway single trade, the bot blocks any live order where:
`total_cost = size * price_cents / 100` exceeds `MAX_SINGLE_ORDER_USD` (default `25.00`).

To install only OpenAI (OpenRouter client) if needed:

```bash
pip install openai
```

Then exit SSH when done: `exit`

---

## 3. Production smoke test (remote)

On the **EC2 instance** (after SSH and `cd ~/kalshi-bot`):

```bash
source venv/bin/activate
python tests/test_infrastructure.py
```

- **Success:** All checks show ✅ (Groq, Gemini Sniper, Gemini Brain, OpenRouter, Database, Milestones). Exit code 0.
- **Failure:** Fix API keys or network on the server; ensure `.env` on EC2 has `OPENROUTER_API_KEY`, `GROQ_API_KEY`, `GOOGLE_API_KEY` (or `GEMINI_API_KEY`), and `DISCORD_WEBHOOK_URL` as needed.

One-liner from your **local** machine (runs the test on the server):

```bash
ssh ubuntu@203.0.113.10 'cd ~/kalshi-bot && source venv/bin/activate && python tests/test_infrastructure.py'
```

---

## 4. Ignition (PM2)

On the **EC2 instance**:

**Restart the app and reload env:**

```bash
cd ~/kalshi-bot
pm2 restart kalshibot-live --update-env
```

*(Paper profile is **`kalshibot`**; live money is **`kalshibot-live`** — check `pm2 list`.)*

**Confirm 15-minute and Hourly loops in logs:**

```bash
pm2 logs kalshibot-live --lines 100
```

Look for:
- **15-minute:** e.g. `Tier 0 (15m)`, discovery cycle, `scan_mathematical_edge`, Gemini/Groq Eye chain.
- **Hourly:** e.g. `[HOURLY]`, multi-strike flow, evaluation progress.
- **Polymarket (simulation):** after the cycle dashboard, `PHASE 0 (cross-venue): scanning top N Kalshi market(s) vs Polymarket CLOB [SIMULATION]` (or `skip — no Kalshi candidates` if the tier pool is empty). **`[ARBITRAGE FOUND]`** appears only when a lock-in edge ≥ `POLY_ARB_MIN_LOCKIN_EDGE` is detected.

**Quick grep (on EC2 or via SSH):**

```bash
pm2 logs kalshibot-live --lines 150 --nostream 2>/dev/null | grep -E 'cross-venue|intra-Kalshi|ARBITRAGE'
```

---

## 5. Verification — dashboard and Alpha Saved

On the **EC2 instance**, trigger the daily dashboard once to confirm Discord and “Alpha Saved”:

```bash
cd ~/kalshi-bot
source venv/bin/activate
python discord_dashboard.py
```

- **Success:** Exit code 0; Discord receives the Daily P&L message with **Alpha Saved** and balance/equity.
- **Failure:** Check `DISCORD_WEBHOOK_URL`, DB path, and Kalshi credentials in `.env` on the server.

One-liner from **local**:

```bash
ssh ubuntu@203.0.113.10 'cd ~/kalshi-bot && source venv/bin/activate && python discord_dashboard.py'
```

---

## Quick reference

| Step            | Where   | Command |
|-----------------|---------|--------|
| 1. Deploy       | Local   | `./scripts/deploy_live.sh` (or `aws-deploy` after [ec2_shell_aliases.example.sh](scripts/ec2_shell_aliases.example.sh)) |
| 2. Dependencies | EC2     | `cd ~/kalshi-bot && source venv/bin/activate && pip install -r requirements.txt` |
| 3. Smoke test   | EC2     | `python tests/test_infrastructure.py` |
| 4. Restart      | EC2     | `pm2 restart kalshibot-live --update-env` |
| 5. Logs         | EC2     | `pm2 logs kalshibot-live --lines 100` |
| 6. Dashboard    | EC2     | `python discord_dashboard.py` |

**Note:** **`aws-ssh`**, **`aws-restart`**, **`aws-deploy`**, **`aws-sentry`**, **`aws-logs`**, **`aws-scout`** are **local** helpers in **`scripts/ec2_shell_aliases.example.sh`**. Set **`AWS_REPO`**, then `source` that file (**quote the path** if the repo folder has a space); see **`scripts/zshrc.aws_snippet.zsh`**. **`aws-logs -n`** snapshots repo **`pm2-out.log` / `pm2-err.log`**, else **one** stdout + **one** stderr under **`~/.pm2/logs`** (canonical names or **newest** rotated file per stream); **`aws-logs`** **`tail -f`** the same set. **`aws-restart`** uses a remote **login** shell (**`bash -ls`**) so **`pm2`** is on **`PATH`**, then **`pm2 restart --update-env`**; if that fails it runs **`pm2 start ecosystem.config.js --only $AWS_PM2_APP --update-env`**. **`aws-deploy`** uses **`deploy.local.env`** via **`deploy_live.sh`**. A typical **`~/.zshrc`** **`deploy-bot`** rsync excludes **`.migration_backups/`**, **`scripts/migration.local.env`**, and key **`data/`** PnL / position files so **`--delete`** does not clobber server-only state. SSH helpers read **`REMOTE_*`** from **`$AWS_REPO/deploy.local.env`** when **`AWS_SSH_HOST`** / **`AWS_SSH_KEY`** are unset. **`KB_REPO`** / **`KB_SSH_*`** still work as aliases for backwards compatibility. Run **`aws-*`** on your Mac, not after SSH. (Older docs used **`kb-*`**.)

---

## Verify when SSH’d into EC2

Run these **on the server** (after `aws-ssh` or plain `ssh ...`):

```bash
# .env and key in place
ls -la ~/kalshi-bot/.env ~/kalshi-bot/kalshi_private_key.pem

# Config valid
cd ~/kalshi-bot && source venv/bin/activate && python -c "import config; exit(0 if not config.validate_config() else 1)"

# All 6 Sentry checks
python tests/test_infrastructure.py

# Bot status and logs
pm2 list && pm2 logs kalshibot-live --lines 20 --nostream
```
