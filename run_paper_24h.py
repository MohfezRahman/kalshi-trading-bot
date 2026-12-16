#!/usr/bin/env python3
"""
run_paper_24h.py — Run the bot in paper mode for exactly N hours wall-clock.

If the bot stops for any reason (crash, kill, error), it is restarted
automatically until the wall-clock duration has elapsed.

Use systemd or PM2 on servers for long runs; this script only restarts bot.py.

Usage
-----
  python run_paper_24h.py                    # 24-hour paper run (default)
  python run_paper_24h.py --hours 4          # 4-hour warm-up run
  python run_paper_24h.py --hours 6 --verify # verify paper stats before continuing

Paper-to-Live Transition Gate (--verify)
-----------------------------------------
Pass --verify to require a minimum paper performance before the script exits
successfully.  The gate checks trades.db and rejects the transition if:

  • Fewer than MIN_PAPER_TRADES trades were placed (default: 20)
  • Win rate is below MIN_WIN_RATE (default: 55%)
  • Max drawdown exceeded MAX_PAPER_DRAWDOWN_PCT (default: 20%)

If the gate passes, run_paper_24h.py exits with code 0 and prints the
paper stats alongside a "READY FOR LIVE" banner.

If the gate fails, it exits with code 2 — which tells pm2 / systemd NOT to
automatically flip to live (use a separate deploy script for that).

Exit codes
----------
  0 — completed successfully (or gate passed)
  1 — early Ctrl+C
  2 — gate failed — do NOT go live

Press Ctrl+C to stop early.
"""

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import config

BASE_DIR = Path(__file__).resolve().parent
PYTHON   = BASE_DIR / "venv" / "bin" / "python3"
if not PYTHON.exists():
    PYTHON = Path(sys.executable)
BOT       = BASE_DIR / "bot.py"
LOCK_FILE = BASE_DIR / "bot.lock"

# ── Paper-to-live gate defaults ───────────────────────────────────────────────
MIN_PAPER_TRADES        = 20     # too few trades = no statistical signal
MIN_WIN_RATE            = 0.55   # 55 % minimum before going live
MAX_PAPER_DRAWDOWN_PCT  = 0.20   # abort if paper drawdown hit 20 %

bot_proc        = None
end_time        = None


def _shutdown(signum=0, _frame=None):
    print(f"\n[run_paper_24h] Stopping (signal {signum}).")
    if bot_proc and bot_proc.poll() is None:
        bot_proc.terminate()
        try:
            bot_proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            bot_proc.kill()
    if LOCK_FILE.exists():
        try:
            LOCK_FILE.unlink()
        except Exception:
            pass
    sys.exit(1)


signal.signal(signal.SIGINT,  _shutdown)
signal.signal(signal.SIGTERM, _shutdown)


# ── Paper performance gate ─────────────────────────────────────────────────────

def _check_paper_gate(
    min_trades: int,
    min_win_rate: float,
    max_drawdown: float,
) -> tuple[bool, str]:
    """
    Read trades.db and validate paper performance against the gate thresholds.

    Returns (passed: bool, summary_message: str).
    Imported lazily so the file can still be used without the full bot stack.
    """
    try:
        sys.path.insert(0, str(BASE_DIR))
        from database import TradeDB
        db = TradeDB()
        stats = db.get_performance_summary(days=30)
    except Exception as exc:
        return False, f"Could not read trades.db: {exc}"

    total   = stats.get("total_trades", 0)
    wins    = stats.get("winning_trades", 0)
    win_pct = (wins / total) if total > 0 else 0.0
    max_dd  = abs(stats.get("max_drawdown_pct", 0.0))

    lines = [
        "",
        "═" * 60,
        "  📋 PAPER TRADING PERFORMANCE GATE",
        "═" * 60,
        f"  Total paper trades   : {total:>6}   (need ≥ {min_trades})",
        f"  Win rate             : {win_pct:>6.1%}   (need ≥ {min_win_rate:.0%})",
        f"  Max drawdown         : {max_dd:>6.1%}   (must be < {max_drawdown:.0%})",
        "─" * 60,
    ]

    failures = []
    if total < min_trades:
        failures.append(f"Only {total} trades placed — need at least {min_trades}")
    if win_pct < min_win_rate:
        failures.append(f"Win rate {win_pct:.1%} is below the {min_win_rate:.0%} threshold")
    if max_dd >= max_drawdown:
        failures.append(f"Max drawdown {max_dd:.1%} hit the {max_drawdown:.0%} hard limit")

    if failures:
        lines.append("  ❌ GATE FAILED — do NOT go live:")
        for f in failures:
            lines.append(f"     • {f}")
        lines.append("")
        lines.append("  Run more paper hours, then re-check.")
        lines.append("═" * 60)
        return False, "\n".join(lines)
    else:
        lines.append("  ✅ GATE PASSED — paper performance is acceptable.")
        lines.append("  Next step: python bot.py --trading-money")
        lines.append("  ⚠️  Read RUNBOOK.md before going live.")
        lines.append("═" * 60)
        return True, "\n".join(lines)


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    global bot_proc, end_time

    parser = argparse.ArgumentParser(
        description="Run KalshiBot paper trading for N hours with auto-restart.",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument(
        "--hours",
        type=float,
        default=24.0,
        help="Run for this many wall-clock hours (default: 24)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Run with --trading-money instead of --trading-paper (DANGER: real money)",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help=(
            "After the run, check paper performance against minimum thresholds\n"
            "before exiting.  Exit code 0 = ready for live, 2 = not ready."
        ),
    )
    parser.add_argument(
        "--min-trades",
        type=int,
        default=MIN_PAPER_TRADES,
        help=f"Minimum paper trades required for gate (default: {MIN_PAPER_TRADES})",
    )
    parser.add_argument(
        "--min-win-rate",
        type=float,
        default=MIN_WIN_RATE,
        help=f"Minimum win rate [0–1] required for gate (default: {MIN_WIN_RATE})",
    )
    parser.add_argument(
        "--max-drawdown",
        type=float,
        default=MAX_PAPER_DRAWDOWN_PCT,
        help=f"Max allowed drawdown [0–1] for gate (default: {MAX_PAPER_DRAWDOWN_PCT})",
    )
    args = parser.parse_args()

    duration_secs = int(args.hours * 3600)
    end_time      = time.time() + duration_secs

    trading_flag = "--trading-money" if args.live else "--trading-paper"
    mode_label   = "💰 LIVE (real money)"  if args.live else "🧪 Paper (simulated)"

    print("=" * 50)
    print(f"  KalshiBot v{config.VERSION} — {mode_label}")
    print(f"  Duration : {args.hours:.1f} hours (auto-restart on stop)")
    if args.verify:
        print(f"  Gate     : ≥{args.min_trades} trades, "
              f"≥{args.min_win_rate:.0%} win rate, "
              f"< {args.max_drawdown:.0%} drawdown")
    print("=" * 50)
    print(f"  Started  : {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"  Stop at  : {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(end_time))}")
    print("  Press Ctrl+C to stop early.")
    print()

    run_count = 0
    while time.time() < end_time:
        run_count += 1
        remaining = int(end_time - time.time())
        print(
            f"[run_paper_24h] Run #{run_count} — "
            f"{remaining // 3600}h {(remaining % 3600) // 60}m remaining."
        )

        # Remove stale lock so the bot can start
        if LOCK_FILE.exists():
            try:
                LOCK_FILE.unlink()
                print("[run_paper_24h] Removed stale bot.lock for restart.")
            except Exception as e:
                print(f"[run_paper_24h] Warning: could not remove lock: {e}")

        bot_proc = subprocess.Popen(
            [str(PYTHON), str(BOT), trading_flag],
            cwd=str(BASE_DIR),
            stdout=sys.stdout,
            stderr=sys.stderr,
        )

        # Wait until the bot exits or we hit end_time
        while bot_proc.poll() is None and time.time() < end_time:
            time.sleep(5)

        if time.time() >= end_time:
            if bot_proc.poll() is None:
                print("\n[run_paper_24h] Duration reached — stopping bot.")
                bot_proc.terminate()
                try:
                    bot_proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    bot_proc.kill()
            break

        exit_code = bot_proc.poll()
        print(f"\n[run_paper_24h] Bot exited with code {exit_code}. Restarting in 10s…")
        time.sleep(10)

    print(f"\n[run_paper_24h] Done. Completed {run_count} run(s) over {args.hours:.1f} hours.")

    # ── Clean up ──────────────────────────────────────────────────────────────
    if LOCK_FILE.exists():
        try:
            LOCK_FILE.unlink()
        except Exception:
            pass

    # ── Paper-to-live gate ────────────────────────────────────────────────────
    if args.verify:
        passed, summary = _check_paper_gate(
            min_trades   = args.min_trades,
            min_win_rate = args.min_win_rate,
            max_drawdown = args.max_drawdown,
        )
        print(summary)
        if not passed:
            sys.exit(2)   # signal to CI / deploy scripts: do NOT go live
        # exit(0) falls through naturally on success


if __name__ == "__main__":
    main()
