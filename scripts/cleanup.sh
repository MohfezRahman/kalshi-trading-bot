#!/usr/bin/env bash
set -euo pipefail

# cleanup.sh — keep disk usage under control.
# Strategy:
#   1) pm2 flush (drop cached stdout/stderr buffers)
#   2) delete old *.log / *.log.* files (project + pm2 logs)
#   3) stop once disk usage is below 80% (or after a few passes)

THRESHOLD_PCT="${THRESHOLD_PCT:-80}"
PROJECT_DIR="${PROJECT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
TARGET_DIR="${TARGET_DIR:-$PROJECT_DIR}"

usage_pct() {
  # portable percent from df -P: "Use%" in 5th column (like 37%)
  df -P "$TARGET_DIR" | awk 'NR==2{gsub(/%/,"",$5); print $5}'
}

echo "cleanup.sh: target=$TARGET_DIR threshold=${THRESHOLD_PCT}% current=$(usage_pct)%"

if command -v pm2 >/dev/null 2>&1; then
  pm2 flush || true
fi

passes=0
while [ "$(usage_pct)" -ge "$THRESHOLD_PCT" ] && [ "$passes" -lt 6 ]; do
  passes=$((passes+1))
  echo "cleanup.sh: pass $passes (disk high)"

  # Project logs (safe: only old logs/rotations).
  find "$PROJECT_DIR" -maxdepth 2 -type f \
    \( -name "*.log" -o -name "bot.log.*" -o -name "pm2-out.log" -o -name "pm2-err.log" \) \
    -mtime +2 -print -delete 2>/dev/null || true

  # PM2 logs (user-level)
  PM2_LOG_DIR="${PM2_LOG_DIR:-$HOME/.pm2/logs}"
  if [ -d "$PM2_LOG_DIR" ]; then
    find "$PM2_LOG_DIR" -type f \
      \( -name "*.log" -o -name "*.log.*" \) \
      -mtime +2 -print -delete 2>/dev/null || true
  fi

  # Brief pause so filesystem settles.
  sleep 1
done

echo "cleanup.sh: done (current=$(usage_pct)%)"

