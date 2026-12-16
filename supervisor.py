"""
supervisor.py — Python auto-restart supervisor for KalshiBot
Pure-Python replacement for run.sh; avoids bash shell-init / getcwd sandbox restrictions.
Use on any host (EC2: prefer systemd or PM2; this loop is optional for dev).
"""

import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

# ── Absolute paths — no getcwd dependency ─────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent
PYTHON   = BASE_DIR / "venv" / "bin" / "python3"
BOT      = BASE_DIR / "bot.py"
KALSHI_URL = "https://api.elections.kalshi.com"

bot_proc = None


def _shutdown(signum=0, _frame=None):
    print(f"\n[supervisor] Shutting down (signal {signum}).")
    if bot_proc and bot_proc.poll() is None:
        bot_proc.terminate()
    sys.exit(0)


signal.signal(signal.SIGINT,  _shutdown)
signal.signal(signal.SIGTERM, _shutdown)

# ── Banner ────────────────────────────────────────────────────────────────────
print("==========================================")
print(" Starting KalshiBot Production Supervisor ")
print("==========================================")
print("Press Ctrl+C to stop completely.")
print("If the bot crashes, it will automatically restart in 10 seconds.")
print()

# ── Connectivity check ────────────────────────────────────────────────────────
print(f"[{time.strftime('%c')}] Checking internet connectivity...")
try:
    urllib.request.urlopen(KALSHI_URL, timeout=5)
    print("✅ Kalshi API reachable — proceeding.")
except Exception as exc:
    print(f"⚠️  Kalshi API unreachable ({exc}) — waiting 30 s then trying anyway...")
    time.sleep(30)

print()
print("  Scan interval  : ≤ 60 s (24/7 heartbeat, no long rests)")
print()

# ── Supervisor loop ───────────────────────────────────────────────────────────
while True:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print("==========================================")
    print(f"[{ts}] Starting bot.py...")
    print("==========================================")

    try:
        bot_proc = subprocess.Popen(
            [str(PYTHON), str(BOT)],
            cwd=str(BASE_DIR),   # explicit cwd — no shell getcwd needed
        )
        exit_code = bot_proc.wait()
    except KeyboardInterrupt:
        print(f"\n[{time.strftime('%c')}] Stopped by user.")
        _shutdown()

    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    if exit_code == 0:
        print(f"[{ts}] Bot exited normally (code 0). Restarting in 10 s…")
    elif exit_code in (-2, 130):
        print(f"[{ts}] Bot stopped by user (Ctrl+C). Exiting supervisor.")
        _shutdown()
    else:
        print(f"[{ts}] Bot crashed (code {exit_code}). Restarting in 10 s…")

    try:
        time.sleep(10)
    except KeyboardInterrupt:
        _shutdown()
