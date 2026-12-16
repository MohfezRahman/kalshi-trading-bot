"""
DailyBudgetMonitor — UTC-day cap on OpenRouter + Gemini estimated spend (persisted JSON).
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class DailyBudgetMonitor:
    """
    Hard stop: when (OpenRouter + Gemini) spend >= cap, caller pauses until next UTC day.
    """

    def __init__(self, state_path: Path, cap_usd: float) -> None:
        self._path = state_path
        self._cap_usd = float(cap_usd)
        self._lock = threading.Lock()
        self._date: str = _utc_today()
        self._spend_gemini_usd: float = 0.0
        self._spend_openrouter_usd: float = 0.0
        self._ensure_parent()
        self._load()

    def _ensure_parent(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            logger.debug("DailyBudgetMonitor mkdir: %s", exc)

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            d = raw.get("date_utc") or raw.get("date")
            if d == _utc_today():
                self._date = str(d)
                self._spend_gemini_usd = float(raw.get("spend_gemini_usd", 0.0))
                self._spend_openrouter_usd = float(raw.get("spend_openrouter_usd", 0.0))
                # Legacy single-bucket file
                if "spend_usd" in raw and self._spend_gemini_usd == 0.0 and self._spend_openrouter_usd == 0.0:
                    self._spend_gemini_usd = float(raw.get("spend_usd", 0.0))
            else:
                self._date = _utc_today()
                self._spend_gemini_usd = 0.0
                self._spend_openrouter_usd = 0.0
        except Exception as exc:
            logger.warning("DailyBudgetMonitor load failed: %s", exc)
            self._date = _utc_today()
            self._spend_gemini_usd = 0.0
            self._spend_openrouter_usd = 0.0

    def _save_unlocked(self) -> None:
        try:
            self._path.write_text(
                json.dumps(
                    {
                        "date_utc": self._date,
                        "spend_gemini_usd": round(self._spend_gemini_usd, 6),
                        "spend_openrouter_usd": round(self._spend_openrouter_usd, 6),
                        "spend_total_usd": round(
                            self._spend_gemini_usd + self._spend_openrouter_usd, 6
                        ),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("DailyBudgetMonitor save failed: %s", exc)

    def _rollover_if_needed_unlocked(self) -> None:
        today = _utc_today()
        if today != self._date:
            self._date = today
            self._spend_gemini_usd = 0.0
            self._spend_openrouter_usd = 0.0
            self._save_unlocked()

    @property
    def cap_usd(self) -> float:
        return self._cap_usd

    @property
    def spend_gemini_usd(self) -> float:
        with self._lock:
            self._rollover_if_needed_unlocked()
            return self._spend_gemini_usd

    @property
    def spend_openrouter_usd(self) -> float:
        with self._lock:
            self._rollover_if_needed_unlocked()
            return self._spend_openrouter_usd

    @property
    def spend_today_usd(self) -> float:
        """Combined OpenRouter + Gemini (same as cap check)."""
        with self._lock:
            self._rollover_if_needed_unlocked()
            return self._spend_gemini_usd + self._spend_openrouter_usd

    def is_budget_exceeded(self) -> bool:
        with self._lock:
            self._rollover_if_needed_unlocked()
            total = self._spend_gemini_usd + self._spend_openrouter_usd
            return total >= self._cap_usd

    def add_gemini_usd(self, amount: float) -> None:
        if amount <= 0:
            return
        with self._lock:
            self._rollover_if_needed_unlocked()
            self._spend_gemini_usd += float(amount)
            self._save_unlocked()

    def add_openrouter_usd(self, amount: float) -> None:
        if amount <= 0:
            return
        with self._lock:
            self._rollover_if_needed_unlocked()
            self._spend_openrouter_usd += float(amount)
            self._save_unlocked()

    def add_usd(self, amount: float) -> None:
        """Legacy: attribute spend to Gemini bucket."""
        self.add_gemini_usd(amount)

    def record_gemini_usage(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        rates: dict[str, tuple[float, float]],
        fallback_usd_per_call: float,
    ) -> None:
        inp = max(0, int(input_tokens or 0))
        out = max(0, int(output_tokens or 0))
        key = self._rate_key(model, rates)
        if inp == 0 and out == 0:
            self.add_gemini_usd(fallback_usd_per_call)
            return
        rin, rout = rates.get(key, rates.get("__default__", (0.25, 1.5)))
        usd = (inp / 1_000_000.0) * rin + (out / 1_000_000.0) * rout
        if usd > 0:
            self.add_gemini_usd(usd)

    @staticmethod
    def _rate_key(model: str, rates: dict[str, tuple[float, float]]) -> str:
        """Match longest rate key first so e.g. gemini-1.5-flash-8b beats gemini-1.5-flash."""
        m = (model or "").lower()
        keys = [k for k in rates if k != "__default__"]
        keys.sort(key=len, reverse=True)
        for k in keys:
            if k in m:
                return k
        return "__default__"


# Back-compat alias
DailySpendTracker = DailyBudgetMonitor
