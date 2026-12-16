#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Deque, Optional

from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text


@dataclass
class HudSnapshot:
    total_equity_usd: Optional[float] = None
    seed_usd: Optional[float] = None
    kalshi_cash_usd: Optional[float] = None
    poly_cash_usd: Optional[float] = None
    roi_pct: Optional[float] = None
    ai_spend_usd: float = 0.0
    exec_delta_avg_ms: Optional[float] = None
    exec_delta_p95_ms: Optional[float] = None
    exec_delta_n: int = 0


_RE_BAL = re.compile(r"Balance \(live\): \$(?P<usd>\d+(?:\.\d+)?)")
_RE_SEED = re.compile(r"Seed Capital Set: \$(?P<usd>\d+(?:\.\d+)?)")
_RE_EQUITY = re.compile(r"Total Equity: \$(?P<usd>\d+(?:\.\d+)?)")
_RE_EXEC = re.compile(r"Execution Delta:\s+(?P<ms>\d+)\s+ms")
_RE_MATH = re.compile(r"\[MATH-SNIPER\]|\[SNIPER\]\s+Math-Path\s+SUCCESS")


def _repo_root() -> Path:
    return Path(__file__).resolve().parent


def _default_log_path() -> Path:
    # User asked for data/bot.log, but this repo writes to bot.log.
    repo = _repo_root()
    p1 = repo / "data" / "bot.log"
    p2 = repo / "bot.log"
    return p1 if p1.exists() else p2


def _ai_spend_state_path() -> Path:
    """Same file as `DailyBudgetMonitor` / `AI_SPEND_STATE_PATH`; overridable for Dublin vs local."""
    repo = _repo_root()
    env = os.getenv("HUD_AI_SPEND_PATH") or os.getenv("AI_SPEND_STATE_PATH")
    if env:
        p = Path(env).expanduser()
        return p.resolve() if p.is_absolute() else (repo / p).resolve()
    return repo / "data" / "daily_ai_spend.json"


def get_ai_spend(path: Optional[Path] = None) -> float:
    """
    Read `data/daily_ai_spend.json` (UTC day) and return combined OpenRouter + Gemini spend for today.
    Matches `spend_tracker.DailyBudgetMonitor` persistence shape.
    """
    p = path or _ai_spend_state_path()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not p.exists():
        return 0.0
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return 0.0
    d = raw.get("date_utc") or raw.get("date")
    if d != today:
        return 0.0
    gem = float(raw.get("spend_gemini_usd", 0.0))
    oor = float(raw.get("spend_openrouter_usd", 0.0))
    if gem == 0.0 and oor == 0.0 and "spend_usd" in raw:
        return float(raw.get("spend_usd", 0.0))
    return gem + oor


def _ai_spend_vitals_markup(usd: float) -> str:
    """Burn-rate styling: low = green; nearing typical $5 cap = red."""
    if usd < 1.0:
        return f"[bold green]${usd:,.2f}[/bold green]"
    if usd > 4.0:
        return f"[bold red]${usd:,.2f}[/bold red]"
    return f"${usd:,.2f}"


class TailReader:
    """
    Minimal tail -f reader: yields newly appended lines without rereading the whole file.
    Handles truncation/rotation by resetting when file shrinks.
    """

    def __init__(self, path: Path, *, encoding: str = "utf-8") -> None:
        self.path = path
        self.encoding = encoding
        self._pos = 0
        self._ino: Optional[int] = None

    def _stat(self) -> Optional[os.stat_result]:
        try:
            return self.path.stat()
        except FileNotFoundError:
            return None

    def poll(self, *, max_bytes: int = 256_000) -> list[str]:
        st = self._stat()
        if st is None:
            return []

        ino = getattr(st, "st_ino", None)
        size = int(st.st_size)

        # Rotation or truncation: reset.
        if self._ino is None or (ino is not None and self._ino != ino) or size < self._pos:
            self._ino = ino
            self._pos = max(0, size - max_bytes)  # jump near end for huge logs

        if size == self._pos:
            return []

        nbytes = min(max_bytes, size - self._pos)
        try:
            with self.path.open("rb") as f:
                f.seek(self._pos)
                blob = f.read(nbytes)
                self._pos = f.tell()
        except Exception:
            return []

        try:
            text = blob.decode(self.encoding, errors="replace")
        except Exception:
            text = blob.decode("utf-8", errors="replace")

        # Splitlines keeps partial last line; only return complete lines.
        lines = text.splitlines()
        return lines


def _pct(a: float, b: float) -> Optional[float]:
    if b <= 0:
        return None
    return 100.0 * (a - b) / b


def _p95(vals: list[int]) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    k = int(round(0.95 * (len(s) - 1)))
    return float(s[max(0, min(k, len(s) - 1))])


def _format_usd(x: Optional[float]) -> str:
    return "—" if x is None else f"${x:,.2f}"


def _format_pct(x: Optional[float]) -> str:
    return "—" if x is None else f"{x:+.2f}%"


def _format_ms(x: Optional[float]) -> str:
    return "—" if x is None else f"{x:.0f} ms"


def generate_dashboard(
    *,
    header_title: str,
    snapshot: HudSnapshot,
    log_lines: list[str],
    clip_usd: float,
) -> Layout:
    layout = Layout()
    layout.split_column(Layout(name="header", size=3), Layout(name="body"))
    layout["body"].split_row(Layout(name="pnl"), Layout(name="logs"))

    layout["header"].update(Panel(header_title, style="bold magenta"))

    stats = Table.grid(padding=(0, 1))
    stats.add_row("💰 Total Liquidity:", f"[bold green]{_format_usd(snapshot.total_equity_usd)}[/bold green]")
    stats.add_row("🏛️ Kalshi Cash:", _format_usd(snapshot.kalshi_cash_usd))
    stats.add_row("🌐 Poly Cash:", _format_usd(snapshot.poly_cash_usd))
    stats.add_row("🛡️ Seed:", _format_usd(snapshot.seed_usd))
    stats.add_row("📈 ROI:", f"[bold]{_format_pct(snapshot.roi_pct)}[/bold]")
    stats.add_row("🎯 Clip Size:", f"[bold cyan]${clip_usd:,.2f}[/bold cyan]")
    stats.add_row("🤖 AI Spend Today:", _ai_spend_vitals_markup(float(snapshot.ai_spend_usd)))
    stats.add_row(
        "⏱️ Exec Δ avg/p95:",
        f"{_format_ms(snapshot.exec_delta_avg_ms)} / {_format_ms(snapshot.exec_delta_p95_ms)}  (n={snapshot.exec_delta_n})",
    )
    layout["pnl"].update(Panel(stats, title="Account vitals", border_style="cyan"))

    stream = Text()
    for ln in log_lines:
        # Highlight sniper-related lines.
        if _RE_MATH.search(ln):
            stream.append(ln + "\n", style="bold green")
        elif "ERROR" in ln or "CRITICAL" in ln or "[SECURITY]" in ln:
            stream.append(ln + "\n", style="bold red")
        elif "Execution Delta" in ln:
            stream.append(ln + "\n", style="yellow")
        else:
            stream.append(ln + "\n", style="white")

    layout["logs"].update(Panel(stream, title="Live Sniper Stream", border_style="magenta"))
    return layout


def run() -> None:
    console = Console()
    log_path = Path(os.getenv("HUD_LOG_PATH", str(_default_log_path()))).expanduser()

    header_title = os.getenv(
        "HUD_HEADER",
        "🚀 SENTINEL-X | DUBLIN SNIPER HUD",
    )
    clip_usd = float(os.getenv("HUD_CLIP_USD", "15.0"))

    max_lines = int(os.getenv("HUD_LOG_LINES", "24"))
    exec_window = int(os.getenv("HUD_EXEC_WINDOW", "200"))

    # Rolling state
    last_lines: Deque[str] = deque(maxlen=max_lines)
    exec_deltas: Deque[int] = deque(maxlen=exec_window)
    snap = HudSnapshot()

    tail = TailReader(log_path)

    # Prime with a quick read near the end.
    for ln in tail.poll(max_bytes=256_000):
        last_lines.append(ln)

    snap.ai_spend_usd = get_ai_spend()

    with Live(
        generate_dashboard(
            header_title=header_title,
            snapshot=snap,
            log_lines=list(last_lines),
            clip_usd=clip_usd,
        ),
        console=console,
        refresh_per_second=4,
        screen=False,
    ) as live:
        while True:
            new = tail.poll(max_bytes=64_000)
            if new:
                for ln in new:
                    last_lines.append(ln)

                    m = _RE_BAL.search(ln)
                    if m:
                        snap.kalshi_cash_usd = float(m.group("usd"))

                    m = _RE_SEED.search(ln)
                    if m:
                        snap.seed_usd = float(m.group("usd"))

                    m = _RE_EQUITY.search(ln)
                    if m:
                        snap.total_equity_usd = float(m.group("usd"))

                    m = _RE_EXEC.search(ln)
                    if m:
                        try:
                            exec_deltas.append(int(m.group("ms")))
                        except Exception:
                            pass

                # Derive stats
                if snap.total_equity_usd is not None and snap.seed_usd is not None:
                    snap.roi_pct = _pct(snap.total_equity_usd, snap.seed_usd)

                if exec_deltas:
                    vals = list(exec_deltas)
                    snap.exec_delta_n = len(vals)
                    snap.exec_delta_avg_ms = float(sum(vals)) / float(len(vals))
                    snap.exec_delta_p95_ms = _p95(vals)

            snap.ai_spend_usd = get_ai_spend()

            live.update(
                generate_dashboard(
                    header_title=header_title,
                    snapshot=snap,
                    log_lines=list(last_lines),
                    clip_usd=clip_usd,
                )
            )
            time.sleep(0.25)


if __name__ == "__main__":
    run()

