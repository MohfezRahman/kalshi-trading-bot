#!/usr/bin/env bash
# KalshiBot — AWS / EC2 shell helpers (macOS zsh + bash).
# Add to ~/.zshrc (recommended):
#   export AWS_REPO="$HOME/Desktop/Claude/Trading bot"
#   source "$AWS_REPO/scripts/ec2_shell_aliases.example.sh"
# Optional convenience (after source): awsbot() { aws-ssh "$@"; }; deploy-bot() { rsync … "${AWS_REPO}/" "${AWS_SSH_HOST}:${AWS_REMOTE_DIR}/"; }
#
# Paths with a space MUST be quoted:
#   source "$HOME/Desktop/Claude/Trading bot/scripts/ec2_shell_aliases.example.sh"
#
# Hyphenated commands use `function name { }` for zsh/bash.
#
# Config (pick one):
#   (A) export AWS_REPO and keep deploy.local.env under it — REMOTE_* auto-fills SSH; or
#   (B) export AWS_SSH_HOST="ubuntu@203.0.113.10" and AWS_SSH_KEY="${HOME}/.ssh/key.pem"
#
# Backward compat: KB_REPO / KB_SSH_* are still read if AWS_* are unset.
#
# Optional: AWS_REMOTE_DIR (default ~/kalshi-bot), AWS_PM2_APP (default kalshibot-live).

AWS_REMOTE_DIR="${AWS_REMOTE_DIR:-${KB_REMOTE_DIR:-~/kalshi-bot}}"
AWS_PM2_APP="${AWS_PM2_APP:-${KB_PM2_APP:-kalshibot-live}}"
AWS_REPO="${AWS_REPO:-${KB_REPO:-}}"
AWS_SSH_HOST="${AWS_SSH_HOST:-${KB_SSH_HOST:-}}"
AWS_SSH_KEY="${AWS_SSH_KEY:-${KB_SSH_KEY:-}}"

# Mirror legacy names so older ~/.zshrc blocks keep working after source.
KB_REMOTE_DIR="${AWS_REMOTE_DIR}"
KB_PM2_APP="${AWS_PM2_APP}"
KB_REPO="${AWS_REPO}"
KB_SSH_HOST="${AWS_SSH_HOST}"
KB_SSH_KEY="${AWS_SSH_KEY}"

function _aws_load_from_deploy_local_env {
  [[ -n "${AWS_REPO:-}" ]] || return 0
  local f="${AWS_REPO}/deploy.local.env"
  [[ -f "$f" ]] || return 0
  set -a
  # shellcheck disable=SC1090
  source "$f"
  set +a
  local ru="${REMOTE_USER:-ubuntu}"
  case "${AWS_SSH_HOST:-}" in
    ""|*YOUR_SERVER*|*YOUR_EC2_PUBLIC_IP*|*your_ec2_host*)
      [[ -n "${REMOTE_IP:-}" ]] && AWS_SSH_HOST="${ru}@${REMOTE_IP}"
      ;;
  esac
  case "${AWS_SSH_KEY:-}" in
    ""|*YOUR_KEY*|*YOUR_REAL_*|*/your.pem*)
      [[ -n "${REMOTE_KEY:-}" ]] && AWS_SSH_KEY="${REMOTE_KEY}"
      ;;
  esac
  if [[ -n "${AWS_SSH_KEY:-}" && "${AWS_SSH_KEY}" == "~"* ]]; then
    AWS_SSH_KEY="${AWS_SSH_KEY/#\~/${HOME}}"
  fi
  KB_SSH_HOST="${AWS_SSH_HOST}"
  KB_SSH_KEY="${AWS_SSH_KEY}"

  case "${AWS_SSH_HOST:-}:${AWS_SSH_KEY:-}" in
    *YOUR_SERVER*|*YOUR_KEY*|*YOUR_REAL_*|*your_ec2_host*|*YOUR_EC2_PUBLIC_IP*|*/your.pem*)
      echo "aws-env: ${f} still has placeholders — fix REMOTE_IP / REMOTE_KEY (aws-ssh / aws-logs / aws-sentry)." >&2
      ;;
  esac
}

_aws_load_from_deploy_local_env

function _aws_key_path {
  : "${AWS_SSH_KEY:?Set AWS_SSH_KEY or AWS_REPO + deploy.local.env (REMOTE_KEY)}"
  local k="$AWS_SSH_KEY"
  if [[ "${k}" == "~"* ]]; then
    k="${k/#\~/${HOME}}"
  fi
  printf '%s' "$k"
}

function _aws_validate_ssh {
  : "${AWS_SSH_HOST:?Set AWS_SSH_HOST (e.g. ubuntu@PUBLIC_IP)}"
  local k h
  k="$(_aws_key_path)" || return 1
  h="$AWS_SSH_HOST"

  case "${h}:${k}" in
    *your_ec2_host*|*YOUR_SERVER*|*YOUR_EC2_PUBLIC_IP*|*YOUR_KEY*|*YOUR_REAL_*|*/your.pem*)
      echo "aws-*: host/key look like template text ($h / $k)." >&2
      if [[ -n "${AWS_REPO:-}" && -f "${AWS_REPO}/deploy.local.env" ]]; then
        echo "  Edit: ${AWS_REPO}/deploy.local.env" >&2
      else
        echo "  export AWS_SSH_HOST=\"ubuntu@<IP>\" AWS_SSH_KEY=\"\$HOME/.ssh/<file>.pem\"" >&2
      fi
      return 1
      ;;
  esac

  if [[ ! -r "$k" ]]; then
    echo "aws-*: SSH key not readable: $k" >&2
    return 1
  fi
  return 0
}

function aws-ssh {
  _aws_validate_ssh || return 1
  ssh -i "$(_aws_key_path)" \
    -o ConnectTimeout=10 \
    -o ServerAliveInterval=15 \
    -o ServerAliveCountMax=2 \
    -o StrictHostKeyChecking=accept-new \
    "${AWS_SSH_HOST}" "$@"
}

function aws-deploy {
  : "${AWS_REPO:?Set AWS_REPO to repo root (contains scripts/deploy_live.sh)}"
  (cd "${AWS_REPO}" && ./scripts/deploy_live.sh)
}

function aws-sentry {
  _aws_validate_ssh || return 1
  ssh -i "$(_aws_key_path)" "${AWS_SSH_HOST}" \
    "cd ${AWS_REMOTE_DIR} && source venv/bin/activate && python tests/test_infrastructure.py"
}

function aws-restart {
  _aws_validate_ssh || return 1
  # bash -ls: login shell so PATH includes npm-global / nvm pm2; restart then start if restart fails
  ssh -i "$(_aws_key_path)" "${AWS_SSH_HOST}" bash -ls -- "${AWS_PM2_APP}" "${AWS_REMOTE_DIR:-}" <<'EOS'
set -euo pipefail
APP="$1"
RDIR_RAW="$2"
if [[ -z "$RDIR_RAW" || "$RDIR_RAW" == "~" ]]; then
  R="${HOME}/kalshi-bot"
elif [[ "$RDIR_RAW" == /* ]]; then
  R="$RDIR_RAW"
else
  R="${HOME}/${RDIR_RAW#~/}"
fi
cd "$R"
export KALSHI_BOT_ROOT="$R"
set +e
pm2 restart "$APP" --update-env
rc=$?
set -e
if [[ "$rc" -ne 0 ]]; then
  echo "aws-restart: pm2 restart exited $rc — running: pm2 start ecosystem.config.js --only $APP --update-env" >&2
  pm2 start ecosystem.config.js --only "$APP" --update-env
fi
pm2 save
echo "✅ PM2: $APP (restart or start)"
EOS
}

# pm2 logs over SSH often prints only "[TAILING]…". KalshiBot ecosystem writes to
# cwd pm2-out.log / pm2-err.log (see ecosystem.config.js). Fallback ~/.pm2/logs: prefer
# ${APP}-out.log / -error.log, else newest of each glob (do not tail every rotated *-out__*.log).
function aws-logs {
  _aws_validate_ssh || return 1
  local key="$(_aws_key_path)"
  if [[ "${1:-}" == --nostream || "${1:-}" == -n || "${1:-}" == --snap ]]; then
    ssh -i "$key" "${AWS_SSH_HOST}" bash -s -- "$AWS_PM2_APP" "${AWS_REMOTE_DIR:-}" <<'EOS'
set -euo pipefail
APP="$1"
RDIR_RAW="$2"
shopt -s nullglob
if [[ -z "$RDIR_RAW" || "$RDIR_RAW" == "~" ]]; then
  R="${HOME}/kalshi-bot"
elif [[ "$RDIR_RAW" == /* ]]; then
  R="$RDIR_RAW"
else
  R="${HOME}/${RDIR_RAW#~/}"
fi
n=0
for f in "${R}/pm2-out.log" "${R}/pm2-err.log"; do
  [[ -f "$f" && -s "$f" ]] || continue
  n=1
  echo "===== $f (last 120) ====="
  tail -n 120 "$f"
done
if [[ "$n" -eq 0 ]]; then
  d="${HOME}/.pm2/logs"
  tout="" terr=""
  if [[ -f "$d/${APP}-out.log" ]]; then
    tout="$d/${APP}-out.log"
  else
    outs=( "$d/${APP}-out"*.log )
    [[ ${#outs[@]} -gt 0 ]] && tout=$(ls -dt "${outs[@]}" | head -n1)
  fi
  if [[ -f "$d/${APP}-error.log" ]]; then
    terr="$d/${APP}-error.log"
  else
    errs=( "$d/${APP}-error"*.log )
    [[ ${#errs[@]} -gt 0 ]] && terr=$(ls -dt "${errs[@]}" | head -n1)
  fi
  for f in "$tout" "$terr"; do
    [[ -n "$f" && -f "$f" && -s "$f" ]] || continue
    n=1
    echo "===== $f (last 120) ====="
    tail -n 120 "$f"
  done
fi
[[ "$n" -ge 1 ]] || { echo "No pm2-out.log/pm2-err.log under $R and no usable ~/.pm2/logs/${APP}-{out,error}*.log" >&2; exit 1; }
EOS
    return
  fi
  ssh -tt -i "$key" "${AWS_SSH_HOST}" bash -s -- "$AWS_PM2_APP" "${AWS_REMOTE_DIR:-}" <<'EOS'
set -euo pipefail
APP="$1"
RDIR_RAW="$2"
shopt -s nullglob
if [[ -z "$RDIR_RAW" || "$RDIR_RAW" == "~" ]]; then
  R="${HOME}/kalshi-bot"
elif [[ "$RDIR_RAW" == /* ]]; then
  R="$RDIR_RAW"
else
  R="${HOME}/${RDIR_RAW#~/}"
fi
a=()
for f in "${R}/pm2-out.log" "${R}/pm2-err.log"; do [[ -f "$f" ]] && a+=("$f"); done
if [[ ${#a[@]} -eq 0 ]]; then
  d="${HOME}/.pm2/logs"
  if [[ -f "$d/${APP}-out.log" ]]; then
    a+=( "$d/${APP}-out.log" )
  else
    outs=( "$d/${APP}-out"*.log )
    [[ ${#outs[@]} -gt 0 ]] && a+=( "$(ls -dt "${outs[@]}" | head -n1)" )
  fi
  if [[ -f "$d/${APP}-error.log" ]]; then
    a+=( "$d/${APP}-error.log" )
  else
    errs=( "$d/${APP}-error"*.log )
    [[ ${#errs[@]} -gt 0 ]] && a+=( "$(ls -dt "${errs[@]}" | head -n1)" )
  fi
fi
if [[ ${#a[@]} -eq 0 ]]; then echo "No log files under $R or ~/.pm2/logs for $APP" >&2; exit 1; fi
exec tail -n 50 -f "${a[@]}"
EOS
}

function aws-scout {
  _aws_validate_ssh || return 1
  ssh -i "$(_aws_key_path)" "${AWS_SSH_HOST}" \
    "cd ${AWS_REMOTE_DIR} && ./scripts/run_test_scout.sh"
}

# Back-compat convenience alias used in older runbooks/shell habits.
function awsbot { aws-ssh "$@"; }

# Deprecated names (call aws-* in new ~/.zshrc; these delegate for older configs)
function kb-ssh { aws-ssh "$@"; }
function kb-deploy { aws-deploy "$@"; }
function kb-sentry { aws-sentry "$@"; }
function kb-restart { aws-restart "$@"; }
function kb-logs { aws-logs "$@"; }
function kb-scout { aws-scout "$@"; }
