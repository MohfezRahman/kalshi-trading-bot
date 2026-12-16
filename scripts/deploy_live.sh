#!/usr/bin/env bash
# =============================================================================
# KalshiBot v4.9.0-MASTER-AUTO — pytest → preflight → rsync → remote venv + PM2
# =============================================================================
# deploy.local.env (gitignored) must define:
#   REMOTE_IP, REMOTE_KEY=/absolute/or/~/path/to/key.pem
# Optional: REMOTE_USER (default ubuntu), REMOTE_DEST (default ~/kalshi-bot quoted)
#
# All ssh/rsync use: -i "$REMOTE_KEY"
# Server .env is NOT rsync'd — set keys there; live: CONFIRM_LIVE_TRADING=true
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ -f "${ROOT}/deploy.local.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "${ROOT}/deploy.local.env"
  set +a
fi

REMOTE_USER="${REMOTE_USER:-ubuntu}"
REMOTE_IP="${REMOTE_IP:-}"
REMOTE_KEY="${REMOTE_KEY:-}"
_DEFAULT_RD='~/kalshi-bot'
REMOTE_DEST="${REMOTE_DEST:-${_DEFAULT_RD}}"

# Expand leading ~ in REMOTE_KEY
if [[ -n "${REMOTE_KEY}" && "${REMOTE_KEY}" == "~"* ]]; then
  REMOTE_KEY="${REMOTE_KEY/#\~/${HOME}}"
fi

_bad_ip=0
[[ -z "${REMOTE_IP}" ]] && _bad_ip=1
[[ "${REMOTE_IP}" == "YOUR_EC2_PUBLIC_IP" ]] && _bad_ip=1
[[ "${REMOTE_IP}" == "YOUR_SERVER" ]] && _bad_ip=1

if [[ "${_bad_ip}" -eq 1 ]]; then
  echo "❌ REMOTE_IP is missing or still a placeholder — edit deploy.local.env"
  exit 1
fi

if [[ -z "${REMOTE_KEY}" ]]; then
  echo "❌ REMOTE_KEY is not set — add the path to your EC2 .pem in deploy.local.env"
  echo "   Example: REMOTE_KEY=\$HOME/.ssh/my-ec2.pem"
  exit 1
fi

if [[ ! -f "${REMOTE_KEY}" ]]; then
  echo "❌ FILE NOT FOUND: REMOTE_KEY is not a readable file: ${REMOTE_KEY}"
  exit 1
fi

if [[ "${REMOTE_DEST}" == /Users/* || "${REMOTE_DEST}" == /private/* ]]; then
  echo "❌ REMOTE_DEST looks like a macOS path: ${REMOTE_DEST}"
  echo "   Use the server path, e.g. REMOTE_DEST=/home/ubuntu/kalshi-bot or REMOTE_DEST='~/kalshi-bot'"
  exit 1
fi

_sub="${REMOTE_DEST#~/}"
if [[ "${REMOTE_DEST}" == "~/"* ]]; then
  MKDIR_REMOTE="mkdir -p \"\$HOME/${_sub}\""
  SSH_CD="cd \"\$HOME/${_sub}\""
elif [[ "${REMOTE_DEST}" == "~" ]]; then
  MKDIR_REMOTE='mkdir -p "$HOME"'
  SSH_CD='cd "$HOME"'
else
  _q=$(printf '%q' "${REMOTE_DEST}")
  MKDIR_REMOTE="mkdir -p ${_q}"
  SSH_CD="cd ${_q}"
fi

# ssh / rsync share the same identity + timeouts
SSH_BASE=(ssh -i "${REMOTE_KEY}" -o ConnectTimeout=25 -o ConnectionAttempts=1 -o ServerAliveInterval=12 -o ServerAliveCountMax=2 -o StrictHostKeyChecking=accept-new)
remote_ssh() { "${SSH_BASE[@]}" "${REMOTE_USER}@${REMOTE_IP}" "$@"; }

RSYNC_SSH=$(printf 'ssh -i %q -o ConnectTimeout=25 -o ConnectionAttempts=1 -o ServerAliveInterval=12 -o ServerAliveCountMax=2 -o StrictHostKeyChecking=accept-new' "${REMOTE_KEY}")

echo "==> Pre-flight: TCP port 22 → ${REMOTE_IP}"
if command -v nc >/dev/null 2>&1; then
  if ! nc -vz -w 3 "${REMOTE_IP}" 22 2>/dev/null; then
    echo "❌ SECURITY GROUP BLOCKED. Update AWS to allow your current Home IP."
    exit 1
  fi
  echo "    Port 22 reachable."
else
  echo "⚠️  'nc' not found — skipping port check. Install netcat for pre-flight."
fi

echo "==> Running pytest (local)…"
if [[ -x "${ROOT}/venv/bin/python" ]]; then
  "${ROOT}/venv/bin/python" -m pytest tests/ -q
else
  python3 -m pytest tests/ -q
fi

echo "==> SSH: mkdir ${REMOTE_DEST} (identity: ${REMOTE_KEY})"
remote_ssh "set -euo pipefail; ${MKDIR_REMOTE}"

echo "==> Rsync → ${REMOTE_USER}@${REMOTE_IP}:${REMOTE_DEST}/"
rsync -avz --delete \
  -e "${RSYNC_SSH}" \
  --exclude '.git/' \
  --exclude 'venv/' \
  --exclude '.venv/' \
  --exclude '__pycache__/' \
  --exclude '*.pyc' \
  --exclude '.env' \
  --exclude '.env.*' \
  --exclude 'bot.lock' \
  --exclude '*.db' \
  --exclude 'data/daily_ai_spend.json' \
  ./ "${REMOTE_USER}@${REMOTE_IP}:${REMOTE_DEST}/"

echo "==> SSH: venv + pip (on server) + PM2 kalshibot-live"
remote_ssh "set -euo pipefail; ${SSH_CD}; \
  if [[ ! -x venv/bin/python3 ]]; then echo '    (creating venv on server…)'; python3 -m venv venv; fi; \
  ./venv/bin/pip install --upgrade -r requirements.txt; \
  pm2 delete all || true; pm2 flush; \
  pm2 start bot.py --interpreter ./venv/bin/python3 --name kalshibot-live -- --trading-money; \
  pm2 save; pm2 status"

echo "✅ Deploy finished. Logs:"
echo "   ssh -i \"${REMOTE_KEY}\" -o ConnectTimeout=25 ${REMOTE_USER}@${REMOTE_IP} 'pm2 logs kalshibot-live'"
