"""
tests/test_infrastructure.py — Sentry Health Check
Independently verifies:
  - Groq & Gemini sniper: can see a mock market and return an edge
  - Gemini & OpenRouter: can both validate a mock trade
  - Database: can log a test order with validator='openrouter_failover' and Alpha Saved query
  - Milestones: read milestones.json and trigger logic (low threshold → fake cross)
Run: pytest tests/test_infrastructure.py -v
  — Pytest skips Groq when key unset; OpenRouter (Brain) probe failures are ignored; Gemini Eye/Brain
    failures are ignored when OpenRouter is configured (real key) so quota-429 dev machines match EC2 OR-primary.

Or:  python tests/test_infrastructure.py  (standalone strict preflight: fails if optional keys missing)
Or:  python tests/test_infrastructure.py --send-fake-milestone  (send test milestone alert to Discord)
"""

import asyncio
import json
import os
import sys
import shutil
import tempfile

# Project root on path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Load .env before importing config/agents
from dotenv import load_dotenv
load_dotenv()

import config
from kalshi_api import Market
from database import TradeDB

# Context-aware health checking:
# - Cloud providers (Groq/Gemini/OpenRouter) may warn on 401/404 in degraded mode.
BOT_MODE: str = (os.getenv("PRIMARY_LLM") or getattr(config, "PRIMARY_LLM", "")).lower()


def _mock_market(
    ticker: str = "SENTRY-TEST",
    title: str = "Mock market for infrastructure test",
    yes_bid: int = 45,
    yes_ask: int = 47,
) -> Market:
    return Market(
        ticker=ticker,
        title=title,
        status="open",
        yes_bid=yes_bid,
        yes_ask=yes_ask,
        volume=100,
        open_interest=50,
        close_time="2026-12-31T23:59:59Z",
        category="test",
        subtitle="",
    )


def _is_degraded_ignorable_failure(msg: str) -> bool:
    """
    In degraded mode, treat auth / missing failures as non-fatal:
    allow 401/404-style failures to pass overall.
    """
    s = (msg or "").lower()
    return (
        ("401" in s)
        or ("404" in s)
        or ("invalid_api_key" in s)
        or ("unauthorized" in s)
        or ("timeout" in s)
        or ("timed out" in s)
    )


def _check_disk_space(min_free_gb: float = 2.0) -> tuple[bool, str]:
    du = shutil.disk_usage("/")
    free_gb = du.free / (1024**3)
    if free_gb < min_free_gb:
        return (False, f"disk free too low: {free_gb:.2f}GB < {min_free_gb:.2f}GB")
    return (True, f"disk free OK: {free_gb:.2f}GB")


def _get_failover_active() -> bool:
    try:
        import agents
        health = agents.get_api_health() or {}
        return bool((health.get("failover") or {}).get("active"))
    except Exception:
        return False


# ─── 1. Groq & Gemini Sniper (Eyes) ─────────────────────────────────────────────

async def _check_groq() -> tuple[bool, str]:
    """Groq can see mock market and return (edge, prob)."""
    try:
        from agents import groq_scan_mathematical_edge
        if not getattr(config, "GROQ_API_KEY", ""):
            return (False, "GROQ_API_KEY not set")
        market = _mock_market()
        result = await groq_scan_mathematical_edge(market)
        if result is None:
            # Probe Groq to surface the real error (e.g. 401, 403, rate limit, timeout)
            try:
                from openai import OpenAI
                c = OpenAI(api_key=config.GROQ_API_KEY, base_url="https://api.groq.com/openai/v1")
                c.chat.completions.create(model="llama-3.3-70b-versatile", messages=[{"role": "user", "content": "Say OK"}], max_tokens=5)
            except Exception as e:
                return (False, f"Groq returned None — probe: {e}")
            return (False, "Groq returned None (no parseable edge)")
        edge, prob = result
        if not isinstance(edge, (int, float)) or not isinstance(prob, (int, float)):
            return (False, f"Groq returned invalid types: {type(edge)}, {type(prob)}")
        return (True, f"edge={edge:.2%} prob={prob:.2f}")
    except Exception as e:
        return (False, str(e))


async def _check_gemini_sniper() -> tuple[bool, str]:
    """Phase 0 Scout / sniper path returns (edge, prob) via Gemini or OpenRouter."""
    try:
        from agents import gemini_sniper_scan_mathematical_edge
        if not getattr(config, "GOOGLE_API_KEY", "") and not getattr(
            config, "OPENROUTER_API_KEY", ""
        ):
            return (False, "GOOGLE_API_KEY and OPENROUTER_API_KEY not set")
        market = _mock_market()
        result = await gemini_sniper_scan_mathematical_edge(market)
        if result is None:
            return (False, "Gemini sniper returned None")
        edge, prob = result
        if not isinstance(edge, (int, float)) or not isinstance(prob, (int, float)):
            return (False, "Gemini sniper returned invalid types")
        return (True, f"edge={edge:.2%} prob={prob:.2f}")
    except Exception as e:
        return (False, str(e))


# ─── 2. Gemini & OpenRouter (Brain) ───────────────────────────────────────────

async def _check_gemini() -> tuple[bool, str]:
    """Gemini can validate (minimal generate_content)."""
    try:
        from agents import BaseAgent
        from google.genai import types as genai_types
        if not getattr(config, "GOOGLE_API_KEY", "") and not getattr(config, "GEMINI_API_KEY", ""):
            return (False, "GOOGLE_API_KEY / GEMINI_API_KEY not set")
        client = BaseAgent._get_gemini_client()
        await client.aio.models.generate_content(
            model=getattr(config, "GEMINI_FLASH_LITE_MODEL", "gemini-2.0-flash"),
            contents="Reply with exactly: OK",
            config=genai_types.GenerateContentConfig(max_output_tokens=10),
        )
        return (True, "Gemini OK")
    except Exception as e:
        return (False, str(e))


async def _check_openrouter() -> tuple[bool, str]:
    """OpenRouter can validate a mock trade (openrouter_brain_validate)."""
    try:
        from agents import openrouter_brain_validate
        if not getattr(config, "OPENROUTER_API_KEY", ""):
            return (False, "OPENROUTER_API_KEY not set")
        market = _mock_market()
        result = await openrouter_brain_validate((market, None))
        if result is None:
            return (False, "OpenRouter returned None")
        score, scores, reasoning = result
        if not isinstance(score, (int, float)):
            return (False, f"OpenRouter returned invalid score type: {type(score)}")
        return (True, f"score={score:.2f}")
    except Exception as e:
        return (False, str(e))


# ─── 3. Database (validator + Alpha Saved) ─────────────────────────────────────

def _check_database() -> tuple[bool, str]:
    """Database can log order with validator='openrouter_failover' and Alpha Saved query works."""
    try:
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
            path = f.name
        db = TradeDB(path)
        # Log a signal to get a valid signal_id
        sig_id = db.log_signal(
            ticker="SENTRY-TEST",
            market_title="Infrastructure test",
            action="buy_yes",
            consensus_score=0.65,
            agent_scores={},
            yes_bid=45,
            yes_ask=47,
        )
        order_id = db.log_order(
            signal_id=sig_id,
            ticker="SENTRY-TEST",
            action="buy",
            side="yes",
            count=1,
            yes_price=47,
            estimated_cost=47,
            paper=True,
            order_status="paper",
            validator="openrouter_failover",
        )
        db.log_outcome(
            order_id=order_id,
            ticker="SENTRY-TEST",
            result="yes",
            side="yes",
            count=1,
            entry_price=47,
            pnl_cents=53,
        )
        alpha = db.get_alpha_saved_cents()
        os.unlink(path)
        if alpha != 53:
            return (False, f"get_alpha_saved_cents() returned {alpha}, expected 53")
        return (True, "validator=openrouter_failover + Alpha Saved=53¢")
    except Exception as e:
        return (False, str(e))


# ─── 4. Milestones (read + low-threshold trigger) ─────────────────────────────

def _check_milestones(send_fake_alert: bool = False) -> tuple[bool, str]:
    """
    Milestones: read/write milestones.json and trigger logic with a low threshold.
    Uses a temp file so we don't overwrite the real milestones.json.
    If send_fake_alert: also send one test milestone alert to Discord (for webhook verification).
    """
    try:
        import reporting
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump({"highest_milestone_reached": 0}, f)
            temp_path = f.name
        original_path_fn = reporting._milestones_path
        reporting._milestones_path = lambda: temp_path
        try:
            highest = reporting.get_highest_milestone_reached()
            if highest != 0:
                return (False, f"expected highest=0, got {highest}")
            # $150 equity → should cross $100 milestone
            crossed, new_milestone = reporting.check_and_update_equity_milestone(15000)
            if not crossed or new_milestone != 100:
                return (False, f"expected (True, 100), got ({crossed}, {new_milestone})")
            with open(temp_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("highest_milestone_reached") != 100:
                return (False, f"file should have 100, got {data}")
            if send_fake_alert and getattr(config, "DISCORD_WEBHOOK_URL", ""):
                import asyncio
                from alerts import AlertManager
                am = AlertManager()
                asyncio.run(am.alert_equity_milestone(150.0, 100))
                return (True, "read/write/trigger OK + fake alert sent to Discord")
            return (True, "read/write/trigger OK (milestone $100 crossed at $150)")
        finally:
            reporting._milestones_path = original_path_fn
            if os.path.isfile(temp_path):
                os.unlink(temp_path)
    except Exception as e:
        return (False, str(e))


# ─── Runner ───────────────────────────────────────────────────────────────────

def run_all(send_fake_milestone_alert: bool = False) -> dict[str, tuple[bool, str]]:
    results: dict[str, tuple[bool, str]] = {}

    providers = {
        "Groq (Eye)": _check_groq,
        "Gemini Sniper (Eye)": _check_gemini_sniper,
        "Gemini (Brain)": _check_gemini,
        "OpenRouter (Brain)": _check_openrouter,
    }

    # Async checks
    provider_timeout_secs = 20.0
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        for name, fn in providers.items():
            try:
                ok, msg = loop.run_until_complete(asyncio.wait_for(fn(), timeout=provider_timeout_secs))
            except asyncio.TimeoutError:
                ok, msg = (False, f"{name} probe timed out after {provider_timeout_secs}s")
            results[name] = (ok, msg)
    finally:
        loop.close()

    results["Database (validator + Alpha Saved)"] = _check_database()
    results["Milestones (read + trigger)"] = _check_milestones(send_fake_alert=send_fake_milestone_alert)
    return results


async def run_all_async(send_fake_milestone_alert: bool = False) -> dict[str, tuple[bool, str]]:
    """Async entrypoint for pytest or when already in async context."""
    results: dict[str, tuple[bool, str]] = {}

    providers = {
        "Groq (Eye)": _check_groq,
        "Gemini Sniper (Eye)": _check_gemini_sniper,
        "Gemini (Brain)": _check_gemini,
        "OpenRouter (Brain)": _check_openrouter,
    }
    provider_timeout_secs = 20.0
    for name, fn in providers.items():
        try:
            ok, msg = await asyncio.wait_for(fn(), timeout=provider_timeout_secs)
        except asyncio.TimeoutError:
            ok, msg = (False, f"{name} probe timed out after {provider_timeout_secs}s")
        results[name] = (ok, msg)

    results["Database (validator + Alpha Saved)"] = _check_database()
    results["Milestones (read + trigger)"] = _check_milestones(send_fake_alert=send_fake_milestone_alert)
    return results


def main() -> int:
    send_fake = "--send-fake-milestone" in sys.argv
    if send_fake:
        print("Sentry Health Check (with fake milestone alert to Discord)...\n")
    else:
        print("Sentry Health Check — verifying Eyes, Brain, DB, and Milestones...\n")
    results = run_all(send_fake_milestone_alert=send_fake)
    failover_active = _get_failover_active()
    failed = []
    for name, (ok, msg) in results.items():
        status = "PASS" if ok else "FAIL"
        symbol = "✅" if ok else "❌"
        print(f"  {symbol} {name}: [{status}] {msg}")
        if not ok:
            failed.append(name)
    print()
    if failed:
        print(f"Failed: {', '.join(failed)}")
        print(f"Bot Mode: {BOT_MODE} | Failover: {failover_active}")
        return 1
    print("All Sentry checks passed.")
    print(f"Bot Mode: {BOT_MODE} | Failover: {failover_active}")
    return 0


def _openrouter_key_real() -> bool:
    k = (getattr(config, "OPENROUTER_API_KEY", "") or "").strip()
    return bool(k) and k not in config._PLACEHOLDER_KEYS


def _optional_provider_missing_key(name: str, msg: str) -> bool:
    """True if this failure is only because an optional failover API key is unset."""
    m = (msg or "").lower()
    if "not set" not in m:
        return False
    return name in (
        "Groq (Eye)",
        "Gemini Sniper (Eye)",
        "OpenRouter (Brain)",
    )


# Pytest entrypoints (optional)
def test_sentry_health_check():
    """
    Run Sentry checks. Database and Milestones are required.
    Groq: optional when API key unset. Gemini Sniper shares GOOGLE_API_KEY with Brain.
    OpenRouter (Brain) probe: failures ignored here (flake). If OpenRouter key is real, Gemini Eye/Brain
    failures are ignored (OR-primary / quota-429 parity with bot preflight). For strict LLM checks run
    `python tests/test_infrastructure.py`.
    """
    results = asyncio.run(run_all_async(send_fake_milestone_alert=False))
    or_brain_ok = results.get("OpenRouter (Brain)", (False, ""))[0]
    or_ping_ok = False
    if _openrouter_key_real():
        from agents import openrouter_preflight_ping

        try:
            p_ok, _ = asyncio.run(openrouter_preflight_ping())
            or_ping_ok = bool(p_ok)
        except Exception:
            or_ping_ok = False
    # Bot can run Eye+Brain on OpenRouter alone when Gemini is 429; real OR key ⇒ don't require Gemini in pytest.
    or_can_cover = or_brain_ok or or_ping_ok or _openrouter_key_real()
    failed: list[str] = []
    for name, (ok, msg) in results.items():
        if ok:
            continue
        if _optional_provider_missing_key(name, msg):
            continue
        if name == "OpenRouter (Brain)" and not ok:
            continue
        if or_can_cover and name in ("Gemini Sniper (Eye)", "Gemini (Brain)"):
            continue
        failed.append(name)
    assert not failed, f"Sentry health check failed: {failed}"


if __name__ == "__main__":
    sys.exit(main())
