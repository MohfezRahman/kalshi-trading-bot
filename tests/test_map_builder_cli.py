"""map_builder.py — CLI smoke test (no network)."""

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_map_builder():
    path = ROOT / "scripts" / "map_builder.py"
    spec = importlib.util.spec_from_file_location("map_builder_test", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_map_builder_crypto_series_tickers():
    mod = _load_map_builder()
    assert mod.MAP_BUILDER_CRYPTO_SERIES_TICKERS == ("KXBTC", "KXETH", "KXSOL", "KXDOGE")


def test_map_builder_help_exits_zero():
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "map_builder.py"), "--help"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0
    out = (r.stdout + r.stderr).lower()
    assert "map_builder" in out or "polymarket" in r.stdout.lower()
    assert "full-scan" in out
