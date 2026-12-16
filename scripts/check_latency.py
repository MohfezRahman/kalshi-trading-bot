#!/usr/bin/env python3
"""
check_latency.py — latency probe for Sentinel-X migration decisions.

Runs on the machine/host whose network topology you care about:
to satisfy "Latency First" for Polymarket lag, run this from your AWS instance
in eu-west-2 (London) and/or your current us-east-1 instance.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from typing import Optional

import httpx

import config
from kalshi_api import KalshiClient


async def _measure_get(url: str, *, timeout_s: float = 5.0) -> tuple[Optional[int], Optional[float], Optional[str]]:
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            r = await client.get(url)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            return r.status_code, dt_ms, None
    except Exception as exc:
        dt_ms = (time.perf_counter() - t0) * 1000.0
        return None, dt_ms, str(exc)[:160]


async def _measure_kalshi_balance_rtt_ms() -> tuple[Optional[float], Optional[str]]:
    """
    Signed call that exercises Kalshi API request path.
    Requires Kalshi keys + private key file to be present.
    """
    client = KalshiClient()
    try:
        t0 = time.perf_counter()
        await client.get_balance()
        dt_ms = (time.perf_counter() - t0) * 1000.0
        return dt_ms, None
    except Exception as exc:
        return None, str(exc)[:200]
    finally:
        try:
            await client.close()
        except Exception:
            pass


def _print_migration_commands(threshold_ms: float) -> None:
    print("\n==> Latency threshold exceeded; suggested eu-west-2 migration commands")
    print(f"    Threshold: {threshold_ms:.0f}ms")
    print("\n# High-level zero-downtime approach (avoid double live trading):")
    print("1) Deploy to the eu-west-2 instance as PAPER first (warm WSS + AI).")
    print("2) Verify health (WSS connected + /health endpoint is OK).")
    print("3) Switch eu-west-2 instance from paper → live.")
    print("4) Stop the us-east-1 live PM2 app.")
    print("\n# 0) Prepare deploy.local.env (gitignored):")
    print("   cp deploy.local.env.example deploy.local.env")
    print("   # edit deploy.local.env: REMOTE_IP=EUW2_PUBLIC_IP, REMOTE_KEY=/path/to/key.pem")
    print("\n# 1) rsync app code to eu-west-2 (preserve server env/secrets separately):")
    print("   rsync -avz --delete \\")
    print("     --exclude 'venv/' --exclude '.venv/' --exclude '__pycache__/' \\")
    print("     --exclude '*.db' --exclude 'milestones.json' --exclude '.env' --exclude '*.pem' \\")
    print("     --exclude '*.db' --exclude '.git/' \\")
    print("     ./ user@<EUW2_HOST>:/home/ubuntu/kalshi-bot/")
    print("\n# 2) Start paper on eu-west-2 (safe warmup):")
    print("   ssh user@<EUW2_HOST> 'cd ~/kalshi-bot && pm2 delete kalshibot-live || true && pm2 start ecosystem.config.js --only kalshibot && pm2 save'")
    print("\n# 3) Verify (from inside eu-west-2 instance):")
    print("   ssh user@<EUW2_HOST> 'curl -s http://127.0.0.1:8080/health && pm2 logs kalshibot --lines 50 --nostream'")
    print("\n# 4) Switch to live:")
    print("   ssh user@<EUW2_HOST> 'pm2 delete kalshibot && pm2 delete kalshibot-live || true && pm2 start ecosystem.config.js --only kalshibot-live && pm2 save'")
    print("\n# 5) Stop old live app on us-east-1: (after eu-west-2 live is healthy)")
    print("   ssh user@<USE1_HOST> 'pm2 delete kalshibot-live || true && pm2 save'")


async def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--threshold-ms", type=float, default=200.0, help="Migration trigger RTT threshold")
    p.add_argument("--clob-health-path", default=None, help="Path under POLY_CLOB_HOST to probe (default: /health)")
    p.add_argument(
        "--strict",
        action="store_true",
        help="Exit 3 if CLOB or Kalshi RTT could not be measured (migration / preflight gate).",
    )
    args = p.parse_args()

    health_path = args.clob_health_path or "/health"
    clob_host = str(getattr(config, "POLY_CLOB_HOST", "https://clob.polymarket.com")).rstrip("/")
    clob_url = clob_host + "/" + health_path.lstrip("/")

    clob_status, clob_rtt_ms, clob_err = await _measure_get(clob_url)
    print(f"Polymarket CLOB health: url={clob_url}")
    if clob_rtt_ms is not None:
        print(f"  rtt_ms={clob_rtt_ms:.1f}  status={clob_status}  err={clob_err or '-'}")
    else:
        print(f"  rtt_ms=NA  status={clob_status}  err={clob_err or '-'}")

    kalshi_rtt_ms, kalshi_err = await _measure_kalshi_balance_rtt_ms()
    print("Kalshi API ping (signed /portfolio/balance):")
    if kalshi_rtt_ms is not None:
        print(f"  rtt_ms={kalshi_rtt_ms:.1f}  err=-")
    else:
        print(f"  rtt_ms=NA  err={kalshi_err or '-'}")

    if args.strict:
        if clob_rtt_ms is None or clob_err:
            print("\nstrict: Polymarket CLOB probe failed — cannot verify latency.", file=sys.stderr)
            return 3
        if kalshi_rtt_ms is None or kalshi_err:
            print("\nstrict: Kalshi balance probe failed — cannot verify latency.", file=sys.stderr)
            return 3

    exceeded = False
    if clob_rtt_ms is not None and clob_rtt_ms > args.threshold_ms:
        exceeded = True
    if kalshi_rtt_ms is not None and kalshi_rtt_ms > args.threshold_ms:
        exceeded = True

    if exceeded:
        _print_migration_commands(args.threshold_ms)
        return 2
    print(f"\nLatency within threshold (<= {args.threshold_ms:.0f} ms on measured legs).")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

