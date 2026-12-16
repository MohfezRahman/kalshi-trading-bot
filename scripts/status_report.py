"""
status_report.py — one-shot dashboard for bot health.

Shows:
  - PM2 status for kalshibot-live
  - Available RAM vs 1.5GB threshold
  - Observation Only state + minutes remaining (from data/bot_status.json)
  - Last 3 signal rows from trades.db (signals table)

Designed to run quickly anytime.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Optional
import re

from rich.console import Console
from rich.panel import Panel
from rich.table import Table


def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _pm2_process_running(process_name: str, timeout_secs: float = 1.2) -> dict[str, Any]:
    """
    Return:
      {"found": bool, "status": str, "raw": {...}} (best-effort)
    """
    try:
        cp = subprocess.run(
            ["pm2", "jlist"],
            capture_output=True,
            text=True,
            timeout=timeout_secs,
        )
        if cp.returncode != 0:
            return {"found": False, "status": "pm2_error", "raw": {"rc": cp.returncode}}

        data = json.loads(cp.stdout or "[]")
        for p in data:
            name = p.get("name") or (p.get("pm2_env") or {}).get("name")
            if name == process_name:
                status = p.get("pm2_env", {}).get("status") or p.get("status") or "running"
                return {"found": True, "status": str(status), "raw": p}

        return {"found": False, "status": "not_found"}
    except FileNotFoundError:
        return {"found": False, "status": "pm2_missing"}
    except subprocess.TimeoutExpired:
        return {"found": False, "status": "pm2_timeout"}
    except Exception as exc:
        return {"found": False, "status": f"pm2_error: {type(exc).__name__}", "raw": str(exc)[:200]}


def _memory_snapshot(threshold_gb: float = 1.5) -> dict[str, Any]:
    try:
        import psutil  # local import for speed/fallback

        vm = psutil.virtual_memory()
        avail_gb = vm.available / (1024**3)
        return {"available_gb": avail_gb, "threshold_gb": threshold_gb, "ok": avail_gb >= threshold_gb}
    except Exception as exc:
        return {"available_gb": None, "threshold_gb": threshold_gb, "ok": False, "error": str(exc)[:200]}


def _read_bot_status(status_path: Path) -> dict[str, Any]:
    try:
        if not status_path.exists():
            return {"source": "missing", "observation_only_active": None, "observation_only_remaining_minutes": None}
        payload = json.loads(status_path.read_text(encoding="utf-8"))
        obs_active = bool(payload.get("observation_only_active"))
        end_epoch = float(payload.get("observation_only_end_epoch") or 0.0)
        remaining_mins = payload.get("observation_only_remaining_minutes")
        # If remaining_mins is missing, compute from epoch.
        if remaining_mins is None and end_epoch:
            remaining_mins = max(0.0, end_epoch - time.time()) / 60.0
        return {
            "source": "file",
            "observation_only_active": obs_active,
            "observation_only_remaining_minutes": remaining_mins,
            "updated_at_epoch": payload.get("updated_at_epoch"),
        }
    except Exception:
        return {"source": "error", "observation_only_active": None, "observation_only_remaining_minutes": None}


def _read_last_signals(db_path: Path, limit: int = 3) -> list[dict[str, Any]]:
    if not db_path.exists():
        return []

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT id, created_at, ticker, action, consensus_score
            FROM signals
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _dependency_safety_guard(cache_hours: float = 6.0, timeout_seconds: float = 60.0) -> dict[str, Any]:
    """
    Runs safety scan against requirements.txt and reports critical findings.
    Uses a small cache to keep the status dashboard fast.
    """
    root = _project_root()
    cache_path = root / "data" / "safety_status_cache.json"
    now = time.time()

    try:
        if cache_path.exists():
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
            ts = float(payload.get("updated_at_epoch") or 0.0)
            if ts and (now - ts) < cache_hours * 3600:
                return payload.get("data") or {"ok": False, "source": "cache_corrupt"}
    except Exception:
        pass

    req_path = root / "requirements.txt"
    if not req_path.exists():
        data = {"ok": False, "source": "missing_requirements", "error": f"requirements.txt not found at {req_path}"}
        return data

    try:
        cp = subprocess.run(
            # `safety check` is deprecated; use the newer `safety scan`.
            ["safety", "scan", "--target", str(req_path), "--output", "screen"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        out = (cp.stdout or "") + "\n" + (cp.stderr or "")
        up = out.upper()

        # Conservative heuristic: treat HIGH/CRITICAL as "critical vulnerabilities".
        critical_found = bool(re.search(r"\bCRITICAL\b", up)) or bool(re.search(r"\bHIGH\b", up))

        no_known = (
            "NO KNOWN VULNERABILITIES FOUND" in up
            or "NO KNOWN VULNERABILITIES" in up
            or "NO VULNERABILITIES FOUND" in up
        )
        if no_known:
            critical_found = False

        data = {
            "ok": not critical_found,
            "source": "safety",
            "critical_found": critical_found,
            "returncode": cp.returncode,
        }
    except FileNotFoundError:
        data = {"ok": False, "source": "safety_missing", "error": "`safety` not installed in this environment"}
    except subprocess.TimeoutExpired:
        data = {"ok": False, "source": "safety_timeout", "error": f"safety scan exceeded {timeout_seconds}s timeout"}
    except Exception as exc:
        data = {"ok": False, "source": "safety_error", "error": str(exc)[:200]}

    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_payload = {"updated_at_epoch": now, "data": data}
        cache_path.write_text(json.dumps(cache_payload, indent=2), encoding="utf-8")
    except Exception:
        pass

    return data


def main() -> None:
    console = Console()
    root = _project_root()

    # DB + status file paths
    try:
        import config as _cfg

        db_path = Path(getattr(_cfg, "DB_PATH", str(root / "trades.db")))
        _ver = getattr(_cfg, "VERSION", _cfg.__version__)
    except Exception:
        db_path = root / "trades.db"
        _ver = "unknown"

    bot_status_path = root / "data" / "bot_status.json"

    pm2 = _pm2_process_running("kalshibot-live")
    mem = _memory_snapshot(threshold_gb=1.5)
    dep = _dependency_safety_guard()
    bot_status = _read_bot_status(bot_status_path)
    last_signals = _read_last_signals(db_path)

    # ── Render ─────────────────────────────────────────────────────────────
    status_tbl = Table.grid(expand=True)
    status_tbl.add_column(justify="left")

    pm2_line = (
        f"PM2: found={pm2.get('found')} status={pm2.get('status')}"
        if pm2.get("found")
        else f"PM2: found={pm2.get('found')} status={pm2.get('status')}"
    )

    mem_ok = mem.get("ok")
    if mem_ok is True:
        mem_line = f"RAM: available={mem['available_gb']:.2f}GB (threshold {mem['threshold_gb']:.2f}GB)"
    else:
        mem_line = f"RAM: available={mem.get('available_gb') if mem.get('available_gb') is not None else '—'}GB (threshold {mem['threshold_gb']:.2f}GB)"

    obs_active = bot_status.get("observation_only_active")
    obs_mins = bot_status.get("observation_only_remaining_minutes")
    if obs_active is None:
        obs_line = "Observation Only: unknown"
    elif obs_active:
        obs_line = f"Observation Only: ACTIVE ({obs_mins:.1f} min remaining)"
    else:
        obs_line = "Observation Only: not active"

    last_trade_tbl = Table(title="Last 3 Signals", show_lines=False)
    last_trade_tbl.add_column("id", style="cyan", no_wrap=True)
    last_trade_tbl.add_column("created_at", style="dim")
    last_trade_tbl.add_column("ticker")
    last_trade_tbl.add_column("action")
    last_trade_tbl.add_column("consensus_score", justify="right")

    if last_signals:
        for r in last_signals:
            created = r.get("created_at") or ""
            cs = r.get("consensus_score")
            try:
                cs_str = f"{float(cs):.3f}"
            except Exception:
                cs_str = str(cs)
            last_trade_tbl.add_row(str(r.get("id")), created, str(r.get("ticker") or ""), str(r.get("action") or ""), cs_str)
    else:
        last_trade_tbl.add_row("—", "—", "—", "—", "—")

    top_panel = Panel.fit(
        "\n".join(
            [
                pm2_line,
                mem_line,
                obs_line,
                f"KalshiBot v{_ver}",
                (
                    "Dependency Safety: "
                    + ("OK (no HIGH/CRITICAL found)" if dep.get("ok") else "CRITICAL/HIGH vulnerabilities found")
                ),
            ]
        ),
        title=f"Status Check (kalshibot-live) — v{_ver}",
        border_style="green" if pm2.get("found") and mem.get("ok") else "yellow",
    )

    console.print(top_panel)
    console.print(last_trade_tbl)


if __name__ == "__main__":
    main()

