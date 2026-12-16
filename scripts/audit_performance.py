"""
audit_performance.py — compare Brain decision latency by inference_source.

Schema:
- `signals.inference_source`: cloud tags (GEMINI_CLOUD, OPENROUTER_CLOUD, …)
- Very old DBs may still store a legacy local-hybrid tag on some rows — bucketed separately below.
- `orders.decision_time_s`: seconds from "Start Thinking" to "Order Sent"

Output:
- Rich table: legacy rows vs cloud rows (if present)
- Bottom summary lines for each bucket
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Optional
from statistics import mean

import sys

# Ensure project root (which contains `config.py`) is on sys.path.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config

from rich.console import Console
from rich.table import Table
from rich.text import Text

# DB value kept for reading historical rows only (do not use for new signals).
_LEGACY_INFERENCE_TAG = "MAC_STUDIO"


def _label_for_source(src: str) -> tuple[str, str]:
    """Returns (display_label, rich_style)."""
    if src == _LEGACY_INFERENCE_TAG:
        return ("Pre-cloud (legacy DB rows)", "bold cyan")
    return ("Cloud APIs", "bold magenta")


def _safe_float(x: Any) -> Optional[float]:
    try:
        if x is None:
            return None
        return float(x)
    except Exception:
        return None


def audit(db_path: str) -> None:
    db_file = Path(db_path)
    if not db_file.exists():
        raise SystemExit(f"trades DB not found: {db_file}")

    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row

    total_attempts = conn.execute("SELECT COUNT(*) AS n FROM signals").fetchone()["n"] or 0

    # Decision Time is persisted on orders as `decision_time_s`.
    sig_cols = {row[1] for row in conn.execute("PRAGMA table_info(signals)").fetchall()}
    order_cols = {row[1] for row in conn.execute("PRAGMA table_info(orders)").fetchall()}

    has_inference_source = "inference_source" in sig_cols
    has_decision_time_s = "decision_time_s" in order_cols

    def _fetch_rows(where_extra: str) -> list[sqlite3.Row]:
        inference_expr = (
            "COALESCE(s.inference_source, 'GEMINI_CLOUD')"
            if has_inference_source
            else "'GEMINI_CLOUD'"
        )
        decision_time_expr = "o.decision_time_s" if has_decision_time_s else "(o.exec_delta_ms / 1000.0)"
        decision_time_not_null = "o.decision_time_s IS NOT NULL" if has_decision_time_s else "o.exec_delta_ms IS NOT NULL"
        sql = f"""
            SELECT
              {inference_expr} AS inference_source,
              {decision_time_expr} AS decision_time_s
            FROM orders o
            JOIN signals s ON o.signal_id = s.id
            WHERE o.decision_time_s IS NOT NULL
              AND o.order_status != 'failed'
              {where_extra}
        """
        sql = sql.replace("WHERE o.decision_time_s IS NOT NULL", f"WHERE {decision_time_not_null}")
        return conn.execute(sql).fetchall()

    rows = _fetch_rows("AND o.paper = 0 AND o.order_status = 'executed'")
    if not rows:
        rows = _fetch_rows("")

    legacy_times: list[float] = []
    cloud_times: list[float] = []

    for r in rows:
        src = r["inference_source"] or "GEMINI_CLOUD"
        dt = _safe_float(r["decision_time_s"])
        if dt is None:
            continue
        if src == _LEGACY_INFERENCE_TAG:
            legacy_times.append(dt)
        else:
            cloud_times.append(dt)

    legacy_avg = mean(legacy_times) if legacy_times else None
    cloud_avg = mean(cloud_times) if cloud_times else None

    console = Console()
    console.print("\nPerformance Audit — Brain Decision Latency", style="bold underline")

    tbl = Table(show_header=True, header_style="bold")
    tbl.add_column("Source bucket")
    tbl.add_column("Orders Sent", justify="right")
    tbl.add_column("Decision Time Avg (s)", justify="right")

    legacy_label, legacy_style = _label_for_source(_LEGACY_INFERENCE_TAG)
    cloud_label, cloud_style = _label_for_source("GEMINI_CLOUD")

    tbl.add_row(
        Text(legacy_label, style=legacy_style),
        str(len(legacy_times)),
        f"{legacy_avg:.2f}" if legacy_avg is not None else "n/a",
    )
    tbl.add_row(
        Text(cloud_label, style=cloud_style),
        str(len(cloud_times)),
        f"{cloud_avg:.2f}" if cloud_avg is not None else "n/a",
    )

    console.print(tbl)
    console.print(f"Total attempts (signals): {total_attempts}")

    if legacy_avg is not None:
        console.print(f"Pre-cloud legacy Avg: {legacy_avg:.2f}s")
    else:
        console.print("Pre-cloud legacy Avg: n/a")

    if cloud_avg is not None:
        console.print(f"Cloud decision Avg: {cloud_avg:.2f}s")
    else:
        console.print("Cloud decision Avg: n/a")


def main() -> None:
    db_path = getattr(config, "DB_PATH", "trades.db")
    audit(db_path)


if __name__ == "__main__":
    main()
