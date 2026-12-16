"""
security_masker.py

Secret Masker utility used by:
  - logger.py: prevent secrets from being written to disk
  - alerts.py: prevent secrets from being sent to Discord

Requirement coverage:
  - KALSHI_KEY_ID (config.KALSHI_API_KEY_ID)
  - GEMINI_API_KEY (config.GEMINI_API_KEY or config.GOOGLE_API_KEY)
  - DISCORD_WEBHOOK_URL (config.DISCORD_WEBHOOK_URL)

Implementation:
  - substring replacement (exact match) for the above secret values
  - no regex matching on secrets themselves (avoids accidental redaction)
"""

from __future__ import annotations

import logging
from typing import Any

import config


def _secret_values() -> list[str]:
    """
    Returns a list of exact secret substrings to redact.
    Empty/None values are skipped.
    """
    values: list[str] = []
    for v in (
        getattr(config, "KALSHI_API_KEY_ID", ""),
        # GEMINI_API_KEY naming differs across deployments; mask both.
        getattr(config, "GEMINI_API_KEY", ""),
        getattr(config, "GOOGLE_API_KEY", ""),
        getattr(config, "DISCORD_WEBHOOK_URL", ""),
    ):
        if isinstance(v, str) and v:
            values.append(v)
    # Deduplicate while preserving order.
    deduped: list[str] = []
    seen = set()
    for v in values:
        if v not in seen:
            deduped.append(v)
            seen.add(v)
    return deduped


def mask_secrets(text: str) -> str:
    """
    mask_secrets(text)

    Security requirement:
      - If `text` contains KALSHI_KEY_ID, DISCORD_WEBHOOK_URL, or GEMINI_API_KEY,
        replace the *secret values* with "[REDACTED]".

    Notes:
      - We redact exact configured secret values (exact substring match).
      - If any configured secret is empty/missing, it is skipped.
    """
    if text is None:
        return ""

    # Match the requirement by redacting by configured values.
    s = text
    for secret in _secret_values():
        if secret and secret in s:
            s = s.replace(secret, "[REDACTED]")
    return s


def mask_text(text: Any) -> str:
    """Backward-compatible alias for old callers."""
    try:
        s = text if isinstance(text, str) else str(text)
    except Exception:
        s = ""

    return mask_secrets(s)


def mask_obj(obj: Any) -> Any:
    """
    Recursively mask secrets inside dict/list/tuple structures.
    Leaves non-string primitives untouched (except by string coercion
    when masking is required).
    """
    if obj is None:
        return None
    if isinstance(obj, str):
        return mask_text(obj)
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            out_key = mask_text(k) if isinstance(k, str) else k
            out[out_key] = mask_obj(v)
        return out
    if isinstance(obj, list):
        return [mask_obj(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(mask_obj(v) for v in obj)
    return obj


class SecretMaskingFilter(logging.Filter):
    """Logging filter that masks secrets before emitting to handlers."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            msg = record.msg if isinstance(record.msg, str) else str(record.msg)

        masked = mask_secrets(msg if isinstance(msg, str) else str(msg))
        record.msg = masked
        record.args = ()
        return True

