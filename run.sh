#!/bin/bash
# run.sh — Auto-restart supervisor for KalshiBot
# Always run from the script's own directory (fixes getcwd sandbox errors)
cd "$(dirname "$0")" || exit 1
# caffeinate -dims prevents Mac from sleeping while the bot is active:
#   -d  prevent display sleep
#   -i  prevent idle sleep
#   -m  prevent disk sleep
#   -s  prevent system sleep

echo "=========================================="
echo " Starting KalshiBot Production Supervisor "
echo "=========================================="
echo "Press Ctrl+C to stop completely."
echo "If the bot crashes, it will automatically restart in 10 seconds."
echo "☕  caffeinate active — Mac will NOT sleep while bot is running."
echo

# ── Startup connectivity check ────────────────────────────────────────────────
echo "[$(date)] Checking internet connectivity..."
if ! curl -sf --max-time 5 https://api.elections.kalshi.com > /dev/null 2>&1; then
    echo "⚠️  WARNING: Kalshi API unreachable — check your internet connection."
    echo "Waiting 30s then trying to start anyway..."
    sleep 30
else
    echo "✅ Kalshi API reachable — proceeding."
fi

# ── Speed profile ─────────────────────────────────────────────────────────────
echo
echo "  Scan interval  : 5 min (300s)"
echo "  Markets/cycle  : up to 10"
echo "  Inter-market   : 2s stagger"
echo "  CPU priority   : nice -5 (elevated)"
echo

# Keep the Mac awake for the lifetime of this script
caffeinate -dims &
CAFFEINATE_PID=$!

# Ensure caffeinate is killed when this script exits (Ctrl+C or crash)
trap "kill $CAFFEINATE_PID 2>/dev/null; echo '[$(date)] caffeinate stopped — Mac can sleep again.'; exit 0" INT TERM EXIT

while true; do
    echo "=========================================="
    echo "[$(date)] Starting bot.py..."
    echo "=========================================="

    # Launch with elevated CPU priority (nice -5 = higher priority than default 0)
    nice -n -5 python3 bot.py

    EXIT_CODE=$?

    if [ $EXIT_CODE -eq 0 ]; then
        echo "[$(date)] Bot exited normally (code 0)."
        echo "Restarting in 10 seconds..."
    elif [ $EXIT_CODE -eq 130 ]; then
        echo "[$(date)] Bot stopped by user (Ctrl+C)."
        echo "Exiting supervisor."
        exit 0
    else
        echo "[$(date)] Bot crashed with code $EXIT_CODE."
        echo "Restarting in 10 seconds to recover..."
    fi

    sleep 10
done
