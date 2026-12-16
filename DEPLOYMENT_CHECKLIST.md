# Deployment Checklist — Gemini Eyes, OpenRouter Brain, Daily Dashboard, Equity Milestones

Use this checklist before and after deploying the Sentry (Gemini/OpenRouter), Daily Dashboard, and Equity Milestones changes.

---

## 1. Pre-deploy (local)

- [ ] **Tests (required)** — Run before every deploy:
  - `python tests/test_infrastructure.py` → all 6 Sentry checks ✅
  - `pytest tests/ --ignore=tests/test_time_horizon_priority.py -v -q` → 184 passed
- [ ] **Env**
  - `.env` has `OPENROUTER_API_KEY`, `GOOGLE_API_KEY` (or `GEMINI_API_KEY`), and `DISCORD_WEBHOOK_URL` as needed.
  - `GROQ_API_KEY` and `GOOGLE_API_KEY` (or `GEMINI_API_KEY`) are set for primary Eyes/Brain.
- [ ] **Dependencies**
  - `pip install -r requirements.txt` (includes `openai`, `google-genai`, `groq`, etc.).
- [ ] **Sentry health check**
  - Run the infrastructure test (see §2). All six checks should pass.

---

## 2. Sentry Health Check (`test_infrastructure.py`)

Verifies:

- **Groq & Gemini Sniper:** Mock market → both return an edge (sniper uses `GOOGLE_API_KEY`).
- **Gemini & OpenRouter:** Both can “validate” (Gemini: minimal generate; OpenRouter: `openrouter_brain_validate` on mock market).
- **Database:** Log order with `validator='openrouter_failover'`, log outcome, `get_alpha_saved_cents()` returns expected value.
- **Milestones:** Read/write `milestones.json` with a low threshold (highest=0); pass $150 equity → logic crosses $100 milestone and persists. Optional: send a fake alert to Discord to verify webhook.

**Run (from project root):**

```bash
# Standalone (exit 0 = all pass). Uses a temp file for milestones — does not touch your real milestones.json.
python tests/test_infrastructure.py

# Optional: send one test “Equity Milestone” message to Discord to confirm webhook + formatting
python tests/test_infrastructure.py --send-fake-milestone

# Or with pytest
pytest tests/test_infrastructure.py -v
```

**Expected:** All six lines show ✅ (PASS). Any ❌ (FAIL) must be fixed before deploy.

---

## 3. Dashboard dry-run

Ensures Discord webhook and dashboard SQL (including “Alpha Saved”) work without running the full bot.

**Run (from project root, with `.env` loaded):**

```bash
python discord_dashboard.py
```

- Uses `config.DB_PATH` (e.g. `trades.db`) and `config.DISCORD_WEBHOOK_URL`.
- Fetches balance/positions from Kalshi, runs dashboard SQL (24h trades, Alpha Saved), formats the Daily P&L message, and sends it to Discord.
- **Success:** Exit code 0 and the dashboard message appears in Discord.
- **Failure:** Check `DISCORD_WEBHOOK_URL`, DB path, and Kalshi credentials; fix and re-run.

---

## 4. Deploy to EC2

**Preferred:** `./scripts/deploy_live.sh` with **`deploy.local.env`** (see [DEPLOYMENT_GUIDE.md](DEPLOYMENT_GUIDE.md)). It runs pytest, rsync, remote `pip`, and PM2 **`kalshibot-live`**. Optional local shortcuts: **`aws-deploy`** after sourcing **`scripts/ec2_shell_aliases.example.sh`**.

**Manual rsync (only if you are not using `deploy_live.sh`):**

Push only the app and config. Exclude **venv**, **__pycache__**, **trades.db**, **milestones.json**, and secrets so you don’t overwrite server state.

```bash
rsync -avz --delete \
  --exclude 'venv/' \
  --exclude '.venv/' \
  --exclude '__pycache__/' \
  --exclude '*.pyc' \
  --exclude '*.db' \
  --exclude '.env' \
  --exclude '*.pem' \
  --exclude 'milestones.json' \
  --exclude '.git/' \
  ./ ubuntu@203.0.113.10:~/kalshi-bot/
```

Replace:

- `ubuntu@203.0.113.10` with your EC2 user and host (e.g. `ubuntu@203.0.113.10`).
- Remote path with your server app dir if not `~/kalshi-bot` (match **`REMOTE_DEST`** in **`deploy.local.env`**).

**Notes:**

- **Excluded:** `venv/`, `__pycache__/`, `*.db`, `milestones.json`, `.env`, `*.pem`, `.git/` so server env, DB, and milestone state are preserved.
- After rsync, install/update deps on the server if needed:  
  `ssh ubuntu@203.0.113.10 'cd ~/kalshi-bot && source venv/bin/activate && pip install -r requirements.txt'`

---

## 5. Restart bot and verify (PM2)

**Restart** (production app name is **`kalshibot-live`**; paper profile is **`kalshibot`**):

```bash
ssh ubuntu@203.0.113.10 'cd ~/kalshi-bot && pm2 restart kalshibot-live --update-env'
```

Use `pm2 list` if your process name differs.

**Verify:**

- Process is running and on the new code:
  - `pm2 show kalshibot-live`
  - `pm2 logs kalshibot-live --lines 50`
- Discovery loop:
  - In `pm2 logs kalshibot-live`, look for the **15-minute and Hourly** discovery cycle: e.g. `Tier 0 (15m)`, `Tier 1`, `[HOURLY]`, `scan_mathematical_edge` / Gemini+Groq Eye chain, and evaluation progress. This confirms the Eyes and Hourly multi-strike flow are running.
  - After each cycle dashboard, confirm **Polymarket simulation**: `PHASE 0 (cross-venue): scanning top N` (from `arb_agent`) or `skip — no Kalshi candidates`. Intra-Kalshi arb is separate: `PHASE 0 (intra-Kalshi)`.
- Optional: run Sentry health check on the server once:
  - `ssh ubuntu@203.0.113.10 'cd ~/kalshi-bot && source venv/bin/activate && python tests/test_infrastructure.py'`
  - Or from your Mac: **`aws-sentry`** (after **`source scripts/ec2_shell_aliases.example.sh`** with **`AWS_REPO`** + **`deploy.local.env`**).

---

## 6. Post-deploy

- [ ] Discord: Confirm Market Close Report (5 PM ET), Daily P&L Dashboard (9 AM ET), and Equity Milestone alerts when new $100 peaks are crossed.
- [ ] If something fails: check `pm2 logs`, `.env` on server, and that rsync did not overwrite `.env` or `trades.db`.

---

## Quick reference

| Item              | Command / action |
|-------------------|------------------|
| Sentry health     | `python tests/test_infrastructure.py` |
| Dashboard dry-run | `python discord_dashboard.py` |
| Deploy            | `./scripts/deploy_live.sh` (or §4 rsync) |
| Restart           | `pm2 restart kalshibot-live --update-env` |
| Logs              | `pm2 logs kalshibot-live` |
