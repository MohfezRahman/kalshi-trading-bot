"""
prompts.py — System-only, token-minimal instructions for Kalshi + Gemini.

All model-facing system text uses a single template (no conversational filler).
"""

from __future__ import annotations

# Stable template: one system block; data lives in INPUT. No headers / no chit-chat — JSON_ONLY burn control.
_TASK = "TASK: KALSHI_TRADE_ANALYSIS."
_OUTPUT = "OUTPUT: JSON_ONLY MINIFIED_JSON_ONLY. NO_PROSE NO_MARKDOWN."

# Legacy constant (some logs/tests); effective prompt is built via system_instruction().
MACRO_PREFIX = f"{_TASK} INPUT: (none). {_OUTPUT}"


def system_instruction(body: str) -> str:
    """
    Build one system string: TASK + INPUT + OUTPUT. Idempotent if already formatted.
    Collapses whitespace to shorten tokens.
    """
    b = (body or "").strip()
    collapsed = " ".join(b.split())
    u = collapsed.upper()
    if "KALSHI_TRADE_ANALYSIS" in u and "MINIFIED_JSON_ONLY" in u:
        return collapsed
    if not collapsed:
        return f"{_TASK} INPUT: (none). {_OUTPUT}"
    return f"{_TASK} INPUT: {collapsed}. {_OUTPUT}"


def gemini_user_placeholder() -> str:
    """Minimal user turn when using system-only mode (APIs often require non-empty user)."""
    return "."
