"""
check_health.py — fast EC2 health probe (1-second-ish).

Outputs:
  - Brain / Gemini fallback hints from last 100 lines of bot.log
  - Sniper Guard slippage/cancellation lines summary
  - Disk usage percentage + bold warning when >75%
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any, Optional


def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _get_rich_console():
    try:
        from rich.console import Console  # type: ignore

        return Console()
    except Exception:
        return None


def _read_last_lines(path: Path, max_lines: int = 100, max_bytes: int = 50_000) -> list[str]:
    if not path.exists():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", errors="ignore")
        lines = data.splitlines()
        return lines[-max_lines:]
    except Exception:
        return []


def _disk_usage_percent(target: str = "/") -> float:
    du = shutil.disk_usage(target)
    if du.total <= 0:
        return 0.0
    return (du.used / du.total) * 100.0


def main() -> None:
    root = _project_root()

    # Resolve log file path.
    try:
        import config

        log_path = Path(getattr(config, "LOG_FILE", str(root / "bot.log")))
    except Exception:
        log_path = root / "bot.log"

    lines = _read_last_lines(log_path, max_lines=100)

    # Gemini / failover hints (heuristic from log phrases).
    gemini_fallback_markers = (
        "Falling back to Gemini",
        "Gemini quota",
        "OpenRouter Failover",
        "DeepSeek backup failed",
    )

    brain_cloud_lines = 0
    gemini_fell_back = 0
    sniper_lines: list[str] = []
    canceled = 0
    recovered = 0
    retry_failed = 0

    for ln in lines:
        if "[SNIPER GUARD]" in ln:
            sniper_lines.append(ln)
            if "Canceled trade" in ln:
                canceled += 1
            elif "Price recovered on retry" in ln:
                recovered += 1
            elif "Retry failed" in ln:
                retry_failed += 1

        if any(m in ln for m in gemini_fallback_markers):
            gemini_fell_back += 1
        elif "Gemini" in ln or "Brain" in ln or "OpenRouter" in ln:
            brain_cloud_lines += 1

    # Disk usage (percent).
    try:
        disk_pct = _disk_usage_percent("/")
    except Exception:
        disk_pct = 0.0

    rich_console = _get_rich_console()

    def _bold_warn(s: str) -> str:
        if rich_console is not None:
            # rich understands markup; keep it simple
            return f"[bold red]{s}[/bold red]"
        return s

    header = "EC2 Status Check"
    t = time.time()

    if rich_console is not None:
        from rich.panel import Panel  # type: ignore
        from rich.table import Table  # type: ignore
        from rich.text import Text  # type: ignore

        panel = Panel(
            Text(header, style="bold cyan"),
            title="check_health.py",
            border_style="cyan",
        )
        rich_console.print(panel)

        tbl = Table(show_header=False, box=None)
        tbl.add_row("Log", f"{log_path}")
        tbl.add_row("Tail lines", str(len(lines)))

        tbl.add_row("Brain/Gemini log hits (last 100)", f"[green]{brain_cloud_lines}[/green]")
        tbl.add_row("Failover markers (last 100)", f"[yellow]{gemini_fell_back}[/yellow]")

        if sniper_lines:
            tbl.add_row("Sniper Guard (last 100)", f"canceled={canceled}, recovered={recovered}, retry_failed={retry_failed}")
        else:
            tbl.add_row("Sniper Guard (last 100)", "none")

        if disk_pct >= 75.0:
            disk_line = _bold_warn(f"Disk: {disk_pct:.1f}% used — ⚠️ RUN CLEANUP.SH SOON")
        else:
            disk_line = f"Disk: {disk_pct:.1f}% used"

        tbl.add_row("Disk", disk_line)

        rich_console.print(tbl)

        if sniper_lines:
            rich_console.print(Panel.fit("\n".join(sniper_lines[-6:]), title="Recent [SNIPER GUARD] lines", border_style="magenta"))

    else:
        print(header)
        print(f"Log: {log_path} (tail lines={len(lines)})")
        print(f"Brain/Gemini log hits (last 100): {brain_cloud_lines}")
        print(f"Failover markers (last 100): {gemini_fell_back}")
        print(f"Sniper Guard: canceled={canceled} recovered={recovered} retry_failed={retry_failed} (lines={len(sniper_lines)})")
        if disk_pct >= 75.0:
            print(f"Disk: {disk_pct:.1f}% used — ⚠️ RUN CLEANUP.SH SOON")
        else:
            print(f"Disk: {disk_pct:.1f}% used")
        if sniper_lines:
            print("Recent [SNIPER GUARD] lines:")
            for ln in sniper_lines[-6:]:
                print("  " + ln)

    _elapsed = time.time() - t
    if rich_console is None:
        print(f"(elapsed { _elapsed:.2f}s)")


if __name__ == "__main__":
    main()

