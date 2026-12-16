#!/usr/bin/env python3
"""
Phase 0 Scout connectivity diagnostic (OpenRouter-first).

Uses OPENROUTER_API_KEY with the OpenAI-compatible OpenRouter API.
Model: OPENROUTER_PHASE0_SCOUT_MODEL (default: google/gemini-2.0-flash-001).

Run from project root:
  PYTHONPATH=. ./venv/bin/python scripts/test_scout.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

# Repo root (parent of scripts/)
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from dotenv import load_dotenv


def _load_env() -> Path:
    env_path = _ROOT / ".env"
    load_dotenv(env_path, override=False)
    return env_path


def _missing_or_help(env_path: Path) -> None:
    print(
        f"❌ SCOUT FAILURE — No OPENROUTER_API_KEY after loading {env_path}",
        file=sys.stderr,
    )
    if not env_path.is_file():
        print(
            f"   Hint: cp .env.example .env  (expected at {env_path})",
            file=sys.stderr,
        )
        return
    print(
        "   Fix: set OPENROUTER_API_KEY=… in .env (uncomment/add), then re-run.",
        file=sys.stderr,
    )


async def _run_scout() -> None:
    env_path = _load_env()
    import config

    or_key = (getattr(config, "OPENROUTER_API_KEY", "") or "").strip()
    if not or_key:
        _missing_or_help(env_path)
        sys.exit(1)

    from agents import openrouter_eye_for_model
    from kalshi_api import Market

    model = (
        os.getenv("OPENROUTER_PHASE0_SCOUT_MODEL", "").strip()
        or config.OPENROUTER_PHASE0_SCOUT_MODEL
    )
    max_out = int(getattr(config, "GEMINI_SCOUT_MAX_OUTPUT_TOKENS", 64))

    market = Market(
        ticker="SCOUT-DIAG",
        title="Will BTC be above $100k?",
        status="open",
        yes_bid=40,
        yes_ask=45,
    )

    t0 = time.perf_counter()
    try:
        result = await openrouter_eye_for_model(
            market, model, max_tokens=max_out
        )
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        msg = str(exc).strip() or type(exc).__name__
        print(f"❌ SCOUT FAILURE — {msg} (after {elapsed_ms:.0f}ms)", file=sys.stderr)
        sys.exit(1)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if result is None:
        print(
            f"❌ SCOUT FAILURE — OpenRouter returned None (after {elapsed_ms:.0f}ms)",
            file=sys.stderr,
        )
        sys.exit(1)

    edge, prob = float(result[0]), float(result[1])
    implied = market.yes_ask / 100.0
    scout_score = f"prob_yes={prob:.3f} edge={edge:.3f} implied_yes={implied:.3f} model={model!r}"
    print(f"✅ SCOUT SUCCESS — Latency: {elapsed_ms:.0f}ms — Response: {scout_score}")


def main() -> None:
    asyncio.run(_run_scout())


if __name__ == "__main__":
    main()
