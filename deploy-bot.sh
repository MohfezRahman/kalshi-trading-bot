#!/usr/bin/env bash
# Legacy rsync deploy (DEPLOY_HOST / DEPLOY_SSH_KEY). Prefer ./scripts/deploy_live.sh +
# deploy.local.env for pytest → rsync → remote venv + PM2. Local shell helpers: aws-deploy,
# aws-logs, etc. in scripts/ec2_shell_aliases.example.sh (see DEPLOYMENT_GUIDE.md).
# Deploy Trading bot to EC2 and restart PM2 with fresh env (so SCAN_INTERVAL_SECONDS etc. take effect).
# Keeps server-only secrets intact (.env, *.pem, DB, venv).
set -e
KEY="${DEPLOY_SSH_KEY:-$HOME/.ssh/kalshi-bot.pem}"
# SECURITY: avoid hardcoding any public IP in repo.
# DEPLOY_HOST must be provided via environment, e.g.:
#   DEPLOY_HOST="ubuntu@203.0.113.10"
: "${DEPLOY_HOST:?Set DEPLOY_HOST (e.g. ubuntu@203.0.113.10) before running deploy-bot.sh}"
HOST="${DEPLOY_HOST}"
REMOTE_DIR="${DEPLOY_REMOTE_DIR:-/home/ubuntu/kalshi-bot}"
SRC="$(cd "$(dirname "$0")" && pwd)"

rsync -avz -e "ssh -i \"$KEY\"" \
  --delete \
  --exclude 'venv/' \
  --exclude '.venv/' \
  --exclude '__pycache__/' \
  --exclude '*.pyc' \
  --exclude '*.db' \
  --exclude 'milestones.json' \
  --exclude '.env' \
  --exclude '*.pem' \
  "$SRC/" "$HOST:$REMOTE_DIR/"

ssh -i "$KEY" "$HOST" "set -euo pipefail; \
  cd \"$REMOTE_DIR\"; \
  source venv/bin/activate; \
  export TMPDIR=/dev/shm TMP=/dev/shm TEMP=/dev/shm; \
  echo '[deploy] Installing Python deps...'; \
  # Ensure dotenv exists (bot hard-requires python-dotenv for config import).
  # Some deploys skip full pip install on low disk; keep this lightweight.
  python3 -c 'from dotenv import load_dotenv' >/dev/null 2>&1 || pip install python-dotenv --no-cache-dir >/dev/null; \
  # Disk-full instances can't always run pip successfully even if deps are already installed.
  # If free space is low, skip pip to avoid bricking deploys.
  FREE_GB=\$(df --output=avail -BG / | tail -n 1 | tr -dc '0-9.'); \
  if python3 -c \"import sys; v=float(sys.argv[1]); sys.exit(0 if v>=2.0 else 1)\" \"\$FREE_GB\"; then \
    pip install -r requirements.txt --no-cache-dir >/dev/null; \
  else \
    echo '[deploy] Disk free <2GB: skipping pip install (deps assumed present)'; \
  fi; \
  # Always start kalshibot-live with --trading-money so PAPER_TRADING is False.
  pm2 delete kalshibot-live 2>/dev/null || true; \
  pm2 start bot.py --name kalshibot-live --update-env -- --trading-money"
