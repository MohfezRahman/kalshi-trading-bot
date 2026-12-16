#!/usr/bin/env bash
# =============================================================================
# MIGRATION_FINAL.sh — Sentinel-X migration to Dublin (eu-west-2)
# =============================================================================
# Pre-read: SKILL.md Section 4 (Safety & P&L Integrity) — preserves destination P&L CSV/JSON
#           when they already exist; local data/ is timestamped-backup first.
#           soul.md Section 5 — no fabricated status; verify logs yourself.
#
# From repo root (paths relative to project root resolved inside this script):
#   ./scripts/MIGRATION_FINAL.sh              # default: rsync --dry-run + no remote setup
#   ./scripts/MIGRATION_FINAL.sh --execute    # real rsync + AL2023 deps + secrets + LIVE PM2 (kalshibot-live)
#   ./scripts/MIGRATION_FINAL.sh --execute --paper   # sync + remote pip + probes + PM2 paper (kalshibot)
#
# Prerequisites:
#   cp scripts/migration.local.env.example scripts/migration.local.env
#   # edit DUBLIN_IP, DUBLIN_KEY, VIRGINIA_* for printed cutover commands
#
# Live (--execute) requires local repo-root .env and Kalshi PEM (see KALSHI_PRIVATE_KEY_PATH in .env);
# rsync excludes .env / *.pem — this script uses scp for those files.
#
# Optional: MIGRATION_DUBLIN_IP=x.x.x.x in .env if DUBLIN_IP is unset in migration.local.env
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "==========================================================================="
echo " SKILLS CHECK — SKILL.md Section 4: Safety & P&L Integrity"
echo "==========================================================================="
echo "This section requires that we do not casually alter P&L persistence:"
echo "  • data/pnl_track_book.csv"
echo "  • data/pnl_state.json"
echo ""
echo "This script enforces that by:"
echo "  1) Timestamped backup of local data/ under .migration_backups/ (before rsync)."
echo "  2) If Dublin already has those files, rsync EXCLUDES them so the destination"
echo "     copy is NOT overwritten from Virginia/Mac (structure preserved on Dublin)."
echo "==========================================================================="
echo ""

EXECUTE=0
MIGRATION_PAPER=0
for _arg in "$@"; do
  case "${_arg}" in
    --execute) EXECUTE=1 ;;
    --paper) MIGRATION_PAPER=1 ;;
  esac
done

USE_LIVE=0
if [[ "${EXECUTE}" -eq 1 && "${MIGRATION_PAPER}" -eq 0 ]]; then
  USE_LIVE=1
fi

if [[ "${EXECUTE}" -ne 1 ]]; then
  echo ">>> DEFAULT: dry-run only (rsync -n). Remote host is not modified."
  echo ">>> To perform the migration:  $0 --execute   (LIVE: kalshibot-live + CONFIRM_LIVE_TRADING)"
  echo ">>> Paper only:                 $0 --execute --paper"
  echo ""
fi

MIG_ENV="${ROOT}/scripts/migration.local.env"
if [[ -f "$MIG_ENV" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$MIG_ENV"
  set +a
else
  echo "❌ Missing ${MIG_ENV}" >&2
  echo "   cp scripts/migration.local.env.example scripts/migration.local.env  && edit it" >&2
  exit 1
fi

if [[ -z "${DUBLIN_IP:-}" && -f "${ROOT}/.env" ]]; then
  _mip=$(grep -E '^[[:space:]]*MIGRATION_DUBLIN_IP=' "${ROOT}/.env" 2>/dev/null | tail -1 || true)
  if [[ -n "${_mip}" ]]; then
    DUBLIN_IP="${_mip#*=}"
    DUBLIN_IP="${DUBLIN_IP//\"/}"
    DUBLIN_IP="${DUBLIN_IP//\'/}"
    DUBLIN_IP="$(echo "${DUBLIN_IP}" | xargs)"
  fi
fi

DUBLIN_USER="${DUBLIN_USER:-ubuntu}"
DUBLIN_DEST="${DUBLIN_DEST:-/home/ubuntu/kalshi-bot}"
DUBLIN_KEY="${DUBLIN_KEY:-}"

if [[ -z "${DUBLIN_IP:-}" ]]; then
  echo "❌ DUBLIN_IP empty — set in scripts/migration.local.env or MIGRATION_DUBLIN_IP in .env" >&2
  exit 1
fi
if [[ -z "${DUBLIN_KEY}" ]]; then
  echo "❌ DUBLIN_KEY empty — set path to Dublin .pem in scripts/migration.local.env" >&2
  exit 1
fi
if [[ "${DUBLIN_KEY}" == ~* ]]; then DUBLIN_KEY="${DUBLIN_KEY/#\~/${HOME}}"; fi
if [[ ! -r "${DUBLIN_KEY}" ]]; then
  echo "❌ PEM not found or not readable: ${DUBLIN_KEY}" >&2
  exit 1
fi

DUBLIN_SSH=(ssh -i "${DUBLIN_KEY}" -o ConnectTimeout=25 -o ConnectionAttempts=2 -o StrictHostKeyChecking=accept-new "${DUBLIN_USER}@${DUBLIN_IP}")
RSYNC_RSH=$(printf 'ssh -i %q -o ConnectTimeout=25 -o ConnectionAttempts=2 -o StrictHostKeyChecking=accept-new' "${DUBLIN_KEY}")
SCP_BASE=(scp -i "${DUBLIN_KEY}" -o ConnectTimeout=25 -o ConnectionAttempts=2 -o StrictHostKeyChecking=accept-new)

# ---------------------------------------------------------------------------
# Local backup — entire data/ tree before any sync (SKILL.md / soul.md — P&L + honesty)
# ---------------------------------------------------------------------------
TS="$(date +%Y%m%dT%H%M%S)"
BACKUP_ROOT="${ROOT}/.migration_backups"
mkdir -p "${BACKUP_ROOT}" "${ROOT}/data"
BACKUP_DIR="${BACKUP_ROOT}/data_${TS}"
echo "==> Local backup:  data/  →  ${BACKUP_DIR}"
cp -a "${ROOT}/data" "${BACKUP_DIR}"
echo "    Done."
if [[ -f "${ROOT}/data/pnl_track_book.csv" ]]; then
  cp -a "${ROOT}/data/pnl_track_book.csv" "${BACKUP_ROOT}/pnl_track_book_${TS}.csv"
  echo "==> P&L CSV snapshot: ${BACKUP_ROOT}/pnl_track_book_${TS}.csv"
fi
echo ""

# ---------------------------------------------------------------------------
# If Dublin already has P&L files, do not overwrite from source (exclude from rsync)
# ---------------------------------------------------------------------------
PNL_EXCLUDES=()
for base in pnl_track_book.csv pnl_state.json; do
  if "${DUBLIN_SSH[@]}" "test -f ${DUBLIN_DEST}/data/${base}" 2>/dev/null; then
    PNL_EXCLUDES+=(--exclude "data/${base}")
    echo "==> Dublin already has data/${base} — excluding from rsync (destination preserved)."
  fi
done
[[ ${#PNL_EXCLUDES[@]} -eq 0 ]] || echo ""

# ---------------------------------------------------------------------------
# Rsync — Dublin destination
# ---------------------------------------------------------------------------
RSYNC_FLAGS=(-avz)
if [[ "${EXECUTE}" -ne 1 ]]; then
  RSYNC_FLAGS+=(-n)
  echo "==> rsync (dry-run) → ${DUBLIN_USER}@${DUBLIN_IP}:${DUBLIN_DEST}/"
else
  RSYNC_FLAGS+=(--delete)
  echo "==> rsync (live) → ${DUBLIN_USER}@${DUBLIN_IP}:${DUBLIN_DEST}/"
fi

# Bash 3.2 + set -u: an empty array still errors on "${arr[@]}" — build args without -u for this line.
_rsync_pnl=()
[[ ${#PNL_EXCLUDES[@]} -gt 0 ]] && _rsync_pnl=("${PNL_EXCLUDES[@]}")

set +e
set +u
rsync "${RSYNC_FLAGS[@]}" \
  -e "${RSYNC_RSH}" \
  "${_rsync_pnl[@]}" \
  --exclude 'venv/' \
  --exclude '.venv/' \
  --exclude '__pycache__/' \
  --exclude '.git/' \
  --exclude '.migration_backups/' \
  --exclude 'bot.log' \
  --exclude '.env' \
  --exclude '.env.*' \
  --exclude '*.pem' \
  --exclude '*.db' \
  --exclude 'bot.lock' \
  --exclude 'data/daily_ai_spend.json' \
  "${ROOT}/" "${DUBLIN_USER}@${DUBLIN_IP}:${DUBLIN_DEST}/"
RSYNC_RC=$?
set -u
set -e
if [[ "${RSYNC_RC}" -ne 0 ]]; then
  echo "❌ rsync failed (exit ${RSYNC_RC})." >&2
  exit "${RSYNC_RC}"
fi

echo ""

if [[ "${EXECUTE}" -ne 1 ]]; then
  echo ">>> Dry-run complete. Review output above, then:"
  echo ">>>   $0 --execute        # Dublin LIVE (REAL MONEY)"
  echo ">>>   $0 --execute --paper # Dublin paper (kalshibot)"
  exit 0
fi

# ---------------------------------------------------------------------------
# Live secrets: rsync excludes .env / *.pem — secure copy after sync
# ---------------------------------------------------------------------------
PEM_SRC="${ROOT}/kalshi_private_key.pem"
if [[ -f "${ROOT}/.env" ]]; then
  _pk_line=$(grep -E '^[[:space:]]*KALSHI_PRIVATE_KEY_PATH=' "${ROOT}/.env" | tail -1 || true)
  if [[ -n "${_pk_line}" ]]; then
    _pk="${_pk_line#*=}"
    _pk="${_pk//\"/}"
    _pk="${_pk//\'/}"
    _pk="$(echo "${_pk}" | xargs)"
    if [[ -n "${_pk}" ]]; then
      if [[ "${_pk}" == /* ]]; then
        [[ -r "${_pk}" ]] && PEM_SRC="${_pk}"
      else
        [[ -r "${ROOT}/${_pk}" ]] && PEM_SRC="${ROOT}/${_pk}"
      fi
    fi
  fi
fi

if [[ "${USE_LIVE}" -eq 1 ]]; then
  echo "==========================================================================="
  echo " ⚠️  LIVE MONEY: --execute without --paper  (kalshibot-live)"
  echo "==========================================================================="
  if [[ ! -f "${ROOT}/.env" ]]; then
    echo "❌ Live migration requires ${ROOT}/.env (rsync excludes it — copy must exist locally)." >&2
    exit 1
  fi
  if [[ ! -r "${PEM_SRC}" ]]; then
    echo "❌ Kalshi private key not readable: ${PEM_SRC} (check KALSHI_PRIVATE_KEY_PATH in .env)" >&2
    exit 1
  fi
  if ! SCOUT_CHECK_ROOT="${ROOT}" python3 <<'PY'
import os, re, sys
from pathlib import Path
p = Path(os.environ["SCOUT_CHECK_ROOT"]) / ".env"
text = p.read_text(encoding="utf-8", errors="replace")
for line in text.splitlines():
    if re.match(r"^\s*PAPER_TRADING\s*=\s*true\s*$", line, re.I):
        sys.exit(2)
for line in text.splitlines():
    m = re.match(r"^\s*#*\s*OPENROUTER_API_KEY\s*=\s*(.+)$", line)
    if not m:
        continue
    v = m.group(1).split("#", 1)[0].strip().strip('"').strip("'")
    if v:
        sys.exit(0)
sys.exit(1)
PY
  then
    _rc=$?
    if [[ "${_rc}" -eq 2 ]]; then
      echo "❌ LIVE migration: set PAPER_TRADING=false in ${ROOT}/.env before --execute (avoid syncing paper mode to Dublin)." >&2
      exit 1
    fi
    echo "❌ Phase 0 Scout probe requires a non-empty OPENROUTER_API_KEY= in ${ROOT}/.env" >&2
    echo "   (scripts/test_scout.py uses OpenRouter — see OPENROUTER_PHASE0_SCOUT_MODEL in config)." >&2
    exit 1
  fi
  echo "==> scp: .env + Kalshi PEM → ${DUBLIN_USER}@${DUBLIN_IP}:${DUBLIN_DEST}/"
  _pem_bn="$(basename "${PEM_SRC}")"
  # Existing PEM may be root-owned from a manual sudo copy — scp needs a writable target.
  "${DUBLIN_SSH[@]}" bash -s -- "${DUBLIN_DEST}" "${_pem_bn}" <<'REMOTE_PEM_PREP'
set -euo pipefail
cd "$1"
if [[ -e "$2" ]] && [[ ! -w "$2" ]]; then
  chmod u+w "$2" 2>/dev/null || sudo chown "$(id -u)":"$(id -g)" "$2" || sudo rm -f "$2"
fi
REMOTE_PEM_PREP
  "${SCP_BASE[@]}" "${ROOT}/.env" "${DUBLIN_USER}@${DUBLIN_IP}:${DUBLIN_DEST}/.env"
  "${SCP_BASE[@]}" "${PEM_SRC}" "${DUBLIN_USER}@${DUBLIN_IP}:${DUBLIN_DEST}/${_pem_bn}"
fi

# ---------------------------------------------------------------------------
# Amazon Linux 2023: Node, npm, PM2, dig — only install when something is missing
# ---------------------------------------------------------------------------
echo "==> Remote: AL2023 — Node/npm/pm2/bind-utils (dnf) if needed"
"${DUBLIN_SSH[@]}" bash -s <<'REMOTE_NODE'
set -euo pipefail
if ! command -v dnf >/dev/null 2>&1; then
  echo "    (no dnf — skipping AL2023 Node bundle; install node+pm2 manually if needed)"
  exit 0
fi
need=0
command -v node >/dev/null 2>&1 || need=1
command -v npm >/dev/null 2>&1 || need=1
command -v pm2 >/dev/null 2>&1 || need=1
command -v dig >/dev/null 2>&1 || need=1
if [[ "$need" -eq 0 ]]; then
  echo "    Node/npm/pm2/dig already present."
  exit 0
fi
sudo dnf install -y nodejs npm bind-utils
sudo npm install -g pm2
echo "    Installed node/npm/bind-utils + global pm2."
REMOTE_NODE

# ---------------------------------------------------------------------------
# Kalshi WSS DNS (Errno -2): merge public-DNS A records into /etc/hosts
# ---------------------------------------------------------------------------
echo "==> Remote: Kalshi DNS emergency (scripts/kalshi_dns_hosts_emergency.sh … apply)"
"${DUBLIN_SSH[@]}" bash -s -- "${DUBLIN_DEST}" <<'REMOTE_DNS'
set -euo pipefail
cd "$1"
sudo bash scripts/kalshi_dns_hosts_emergency.sh 8.8.8.8 apply
REMOTE_DNS

# ---------------------------------------------------------------------------
# Remote .env: LIVE guards + Phase0 Scout key (uncomment OPENROUTER_API_KEY if commented)
# ---------------------------------------------------------------------------
if [[ "${USE_LIVE}" -eq 1 ]]; then
  echo "==> Remote .env: CONFIRM_LIVE_TRADING=true; uncomment OPENROUTER_API_KEY if commented"
  _pem_bn="$(basename "${PEM_SRC}")"
  "${DUBLIN_SSH[@]}" bash -s -- "${DUBLIN_DEST}" "${_pem_bn}" <<'REMOTE_ENV'
set -euo pipefail
cd "$1"
PEM_BN="$2"
chmod 600 .env
chmod 600 "${PEM_BN}" 2>/dev/null || true
if grep -qE '^[[:space:]]*#?[[:space:]]*CONFIRM_LIVE_TRADING=' .env; then
  sed -i -E 's/^[[:space:]]*#?[[:space:]]*CONFIRM_LIVE_TRADING=.*/CONFIRM_LIVE_TRADING=true/' .env
else
  printf '\nCONFIRM_LIVE_TRADING=true\n' >> .env
fi
sed -i -E 's/^[[:space:]]*#[[:space:]]*(OPENROUTER_API_KEY=)/\1/' .env
REMOTE_ENV
fi

# ---------------------------------------------------------------------------
# Remote setup: venv, deps, Scout, latency
# ---------------------------------------------------------------------------
echo "==> Remote: pip, Scout probe, latency probe"
"${DUBLIN_SSH[@]}" bash -s -- "${DUBLIN_DEST}" <<'REMOTE_SETUP'
set -euo pipefail
cd "$1"
mkdir -p data
if [[ ! -x venv/bin/python3 ]]; then
  echo "    (creating venv)"
  python3 -m venv venv
fi
./venv/bin/pip install -q --upgrade pip
./venv/bin/pip install -q -r requirements.txt
export PYTHONPATH="$1"
./venv/bin/python scripts/test_scout.py
set +e
./venv/bin/python scripts/check_latency.py --threshold-ms 100 --strict
LAT_RC=$?
set -e
if [[ "${LAT_RC}" -ne 0 ]]; then
  echo "    WARN: check_latency --strict exited ${LAT_RC} — running non-strict snapshot for Dublin RTT"
  ./venv/bin/python scripts/check_latency.py --threshold-ms 100 || true
fi
REMOTE_SETUP

echo ""
if [[ "${USE_LIVE}" -eq 1 ]]; then
  echo "==> Remote: start bot LIVE (REAL MONEY) — pm2 --only kalshibot-live"
  "${DUBLIN_SSH[@]}" bash -s -- "${DUBLIN_DEST}" <<'REMOTE_PM2'
set -euo pipefail
cd "$1"
pm2 delete kalshibot 2>/dev/null || true
pm2 delete kalshibot-live 2>/dev/null || true
pm2 start ecosystem.config.js --only kalshibot-live --update-env
pm2 restart kalshibot-live --update-env
pm2 save
pm2 status
REMOTE_PM2
  _pm_app="kalshibot-live"
else
  echo "==> Remote: start bot PAPER — pm2 --only kalshibot"
  "${DUBLIN_SSH[@]}" bash -s -- "${DUBLIN_DEST}" <<'REMOTE_PM2_PAPER'
set -euo pipefail
cd "$1"
pm2 delete kalshibot-live 2>/dev/null || true
pm2 delete kalshibot 2>/dev/null || true
pm2 start ecosystem.config.js --only kalshibot
pm2 save
pm2 status
REMOTE_PM2_PAPER
  _pm_app="kalshibot"
fi

echo ""
echo "==========================================================================="
echo " POST-DEPLOY — verify health (soul.md §5: confirm in your own logs)"
echo "==========================================================================="
_qk=$(printf '%q' "${DUBLIN_KEY}")
echo "1) Tail PM2 (${_pm_app}):"
echo "     ssh -i ${_qk} ${DUBLIN_USER}@${DUBLIN_IP} 'pm2 logs ${_pm_app} --lines 50 --nostream'"
echo ""
if [[ "${USE_LIVE}" -eq 1 ]]; then
  echo "2) LIVE host is running kalshibot-live — STOP any other live instance (e.g. Virginia) to avoid double-trading."
else
  echo "2) Paper host running kalshibot — flip to LIVE only after inspection:"
  echo "     ssh -i ${_qk} ${DUBLIN_USER}@${DUBLIN_IP} \\"
  echo "       'cd $(printf '%q' "${DUBLIN_DEST}") && pm2 delete kalshibot 2>/dev/null || true && pm2 start ecosystem.config.js --only kalshibot-live && pm2 save'"
  echo ""
  echo "     Ensure Dublin .env has CONFIRM_LIVE_TRADING=true for real-money guards."
fi
if [[ -n "${VIRGINIA_IP:-}" && -n "${VIRGINIA_KEY:-}" && "${USE_LIVE}" -eq 1 ]]; then
  _vk="${VIRGINIA_KEY}"
  [[ "${_vk}" == ~* ]] && _vk="${_vk/#\~/${HOME}}"
  _qvk=$(printf '%q' "${_vk}")
  echo ""
  echo "3) Example — stop Virginia live if cutover is final:"
  echo "     ssh -i ${_qvk} ${VIRGINIA_USER:-ubuntu}@${VIRGINIA_IP} \\"
  echo "       'pm2 delete kalshibot-live 2>/dev/null || true; pm2 save'"
elif [[ "${USE_LIVE}" -eq 1 ]]; then
  echo ""
  echo "3) Set VIRGINIA_* in scripts/migration.local.env for a copy-paste stop-live on the old host."
fi
echo "==========================================================================="
if [[ "${USE_LIVE}" -eq 1 ]]; then
  echo "✅ Migration finished — Dublin LIVE (${_pm_app}). Confirm WSS + Phase0 Scout in logs."
else
  echo "✅ Migration finished — Dublin PAPER (${_pm_app})."
fi
echo "==========================================================================="
