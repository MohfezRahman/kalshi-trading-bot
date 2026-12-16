"""
arb_agent.py — Cross-venue lock-in arb (Kalshi ↔ Polymarket CLOB)

Phase 0 hook: compare Kalshi YES/NO ask prices (cents) with Polymarket outcome
token books (0–1 dollars). A lock-in exists when the cost to buy complementary
legs across venues is below $1.00 per paired share (before exchange fees).

Matching Kalshi → Polymarket
------------------------------
1. **Explicit JSON map (first):** `data/polymarket_kalshi_map.json` is loaded into
   memory at bot startup (`warm_polymarket_kalshi_map_cache`). For each Kalshi
   ticker, if an entry contains **`slug`** or **`gamma_market_id`**, the agent
   resolves **only** via Gamma slug/id — **no** `/public-search` fallback for
   that ticker (even if the slug returns no tradable CLOB pair).
2. **Heuristic (unmapped tickers only):** Gamma `/public-search` from the Kalshi
   title; best fuzzy match vs Polymarket question, gated by
   `POLY_ARB_MATCH_MIN_SCORE`.

Missing file, invalid JSON, or `{}` → empty map; heuristic-only.

**Live execution:** When ``POLY_ARB_SIMULATION_MODE=false`` and **not** paper mode,
the bot places a **limit** buy on Kalshi and a **FOK market** buy on Polymarket
(``POLY_ARB_LIVE_LEG_USD`` per leg, default $2) after balance checks.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Optional

import config
from kalshi_api import Market, OrderResult
import position_lots
from notifier import notify_arbitrage_live_discord, notify_trade_fill_discord
from polymarket_api import (
    PolymarketAPI,
    PolymarketTokenPair,
    PolymarketTopOfBook,
    kalshi_search_query_from_market,
)

logger = logging.getLogger(__name__)

_MAP_FILE = Path(__file__).resolve().parent / "data" / "polymarket_kalshi_map.json"

# In-memory cache populated at startup via warm_polymarket_kalshi_map_cache()
_POLY_MAP_CACHE: Optional[dict[str, Any]] = None

# Log styling (visible on ANSI terminals / PM2)
C_ARB = "\033[93m\033[1m"  # bold yellow
C_GAIN = "\033[92m"  # green
C_DIM = "\033[2m"
C_RESET = "\033[0m"
C_LIVE = "\033[91m\033[1m"  # bold red — live capital


def _arb_live_execution_enabled() -> bool:
    """True only when sim mode is off and the process is in live (non-paper) trading."""
    if getattr(config, "POLY_ARB_SIMULATION_MODE", True):
        return False
    if getattr(config, "PAPER_TRADING", True):
        return False
    return True


@dataclass
class LockInOpportunity:
    kalshi_ticker: str
    poly_slug: str
    poly_question: str
    strategy: str  # "K_YES_POLY_NO" | "K_NO_POLY_YES"
    kalshi_leg_cents: int
    poly_leg_dollars: float
    total_cost_dollars: float
    edge_dollars: float
    kalshi_yes_ask_cents: int
    kalshi_no_ask_cents: int
    poly_yes_ask: Optional[float]
    poly_no_ask: Optional[float]


def _load_map_from_disk() -> dict[str, Any]:
    """Read `polymarket_kalshi_map.json`; never raises. Missing/invalid → {}."""
    if not _MAP_FILE.exists():
        logger.debug(
            "Polymarket map not found: %s — cross-venue matching uses public-search heuristic only",
            _MAP_FILE,
        )
        return {}
    try:
        with open(_MAP_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except json.JSONDecodeError as exc:
        logger.warning("polymarket_kalshi_map.json: invalid JSON (%s) — using empty map", exc)
        return {}
    except OSError as exc:
        logger.warning("polymarket_kalshi_map.json: unreadable (%s) — using empty map", exc)
        return {}
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        logger.warning(
            "polymarket_kalshi_map.json: root must be a JSON object — got %s, using empty map",
            type(raw).__name__,
        )
        return {}
    return raw


def get_kalshi_polymarket_map(force_reload: bool = False) -> dict[str, Any]:
    """
    Return the cached Kalshi ticker → {slug|gamma_market_id} map.
    Reload from disk when ``force_reload`` is True (e.g. after editing the JSON).
    """
    global _POLY_MAP_CACHE
    if not force_reload and _POLY_MAP_CACHE is not None:
        return _POLY_MAP_CACHE
    _POLY_MAP_CACHE = _load_map_from_disk()
    return _POLY_MAP_CACHE


def warm_polymarket_kalshi_map_cache() -> None:
    """Load `data/polymarket_kalshi_map.json` into memory at process startup."""
    m = get_kalshi_polymarket_map()
    n = sum(1 for k in m if not str(k).startswith("_"))
    if n:
        logger.info(
            "Kalshi↔Polymarket map: %d explicit ticker mapping(s) loaded from %s",
            n,
            _MAP_FILE.name,
        )
    else:
        logger.debug(
            "Kalshi↔Polymarket map: empty or missing (%s) — public-search heuristic only",
            _MAP_FILE,
        )


def load_kalshi_polymarket_map() -> dict[str, Any]:
    """Alias for :func:`get_kalshi_polymarket_map` (backward compatible)."""
    return get_kalshi_polymarket_map()


def reload_kalshi_polymarket_map() -> dict[str, Any]:
    """Force reload from disk after manual edits to the JSON file."""
    return get_kalshi_polymarket_map(force_reload=True)


def _normalize_for_match(text: str) -> str:
    t = (text or "").lower()
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"[^a-z0-9$%,.]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def match_score(kalshi_title: str, poly_question: str, poly_event_title: str = "") -> float:
    k = _normalize_for_match(kalshi_title)
    p = _normalize_for_match(poly_question)
    e = _normalize_for_match(poly_event_title)
    s1 = SequenceMatcher(None, k, p).ratio() if k and p else 0.0
    s2 = SequenceMatcher(None, k, e).ratio() if k and e else 0.0
    return max(s1, s2)


def pick_top_kalshi_markets(
    candidates: list[Market],
    signal_cache: dict,
    k: int,
) -> list[Market]:
    """Prefer last-known consensus from signal_cache; tie-break by open interest."""
    seen: set[str] = set()
    combined: list[Market] = []
    for m in candidates or []:
        if m.ticker in seen:
            continue
        seen.add(m.ticker)
        combined.append(m)

    def sort_key(m: Market) -> tuple[float, int]:
        ent = signal_cache.get(m.ticker)
        if ent:
            _, cons, _ = ent
            if cons is not None:
                try:
                    return (float(cons), int(getattr(m, "open_interest", 0) or 0))
                except (TypeError, ValueError):
                    pass
        return (0.5, int(getattr(m, "open_interest", 0) or 0))

    combined.sort(key=sort_key, reverse=True)
    return combined[: max(1, k)]


def _lockin_candidates(
    k_yes_ask: int,
    k_no_ask: int,
    py: PolymarketTopOfBook,
    pn: PolymarketTopOfBook,
) -> list[LockInOpportunity]:
    """k_* in cents; poly asks in dollars."""
    out: list[LockInOpportunity] = []
    k_ya_d = k_yes_ask / 100.0
    k_na_d = k_no_ask / 100.0
    p_yes_ask = py.best_ask
    p_no_ask = pn.best_ask

    if p_no_ask is not None:
        tot = k_ya_d + p_no_ask
        edge = 1.0 - tot
        out.append(
            LockInOpportunity(
                kalshi_ticker="",
                poly_slug="",
                poly_question="",
                strategy="K_YES_POLY_NO",
                kalshi_leg_cents=k_yes_ask,
                poly_leg_dollars=p_no_ask,
                total_cost_dollars=tot,
                edge_dollars=edge,
                kalshi_yes_ask_cents=k_yes_ask,
                kalshi_no_ask_cents=k_no_ask,
                poly_yes_ask=p_yes_ask,
                poly_no_ask=p_no_ask,
            )
        )
    if p_yes_ask is not None:
        tot = k_na_d + p_yes_ask
        edge = 1.0 - tot
        out.append(
            LockInOpportunity(
                kalshi_ticker="",
                poly_slug="",
                poly_question="",
                strategy="K_NO_POLY_YES",
                kalshi_leg_cents=k_no_ask,
                poly_leg_dollars=p_yes_ask,
                total_cost_dollars=tot,
                edge_dollars=edge,
                kalshi_yes_ask_cents=k_yes_ask,
                kalshi_no_ask_cents=k_no_ask,
                poly_yes_ask=p_yes_ask,
                poly_no_ask=p_no_ask,
            )
        )
    return out


async def _kalshi_best_yes_no_asks(client: Any, ticker: str) -> tuple[Optional[int], Optional[int]]:
    try:
        ob = await client.get_orderbook(ticker)
    except Exception as exc:
        logger.debug("Kalshi OB %s: %s", ticker, exc)
        return None, None
    if not ob or not ob.yes_asks or not ob.yes_bids:
        return None, None
    ya = ob.best_ask
    yb = ob.best_bid
    if not ya or not yb:
        return None, None
    no_ask = 100 - yb
    return int(ya), int(no_ask)


async def _resolve_polymarket_pair(api: PolymarketAPI, kalshi: Market, manual: dict) -> Optional[PolymarketTokenPair]:
    """
    Map-first: if ``manual`` has a ``slug`` or ``gamma_market_id`` for this ticker,
    resolve only via Gamma (no ``/public-search``), including when the market is
    missing or not CLOB-tradable (return None without heuristic).
    """
    spec = manual.get(kalshi.ticker) if manual else None
    if isinstance(spec, dict):
        slug = (spec.get("slug") or spec.get("poly_slug") or "").strip()
        gid = spec.get("gamma_market_id") or spec.get("gamma_id") or spec.get("id")

        if slug:
            gm = await api.gamma_market_by_slug(slug)
            if gm:
                pair = api.gamma_market_to_pair(gm)
                if pair:
                    return pair
            logger.info(
                "  Polymarket map: slug %r for %s — no active CLOB pair (explicit map; skipping public-search)",
                slug,
                kalshi.ticker,
            )
            return None

        if gid is not None and str(gid).strip() != "":
            gm = await api.gamma_market_by_numeric_id(str(gid).strip())
            if gm and isinstance(gm, dict):
                pair = api.gamma_market_to_pair(gm)
                if pair:
                    return pair
            logger.info(
                "  Polymarket map: gamma_market_id %r for %s — no active CLOB pair (explicit map; skipping public-search)",
                gid,
                kalshi.ticker,
            )
            return None

        logger.debug(
            "Polymarket map entry for %s has no slug/gamma_market_id — using public-search heuristic",
            kalshi.ticker,
        )

    q = kalshi_search_query_from_market(kalshi.title, kalshi.ticker)
    markets = await api.gamma_public_search(q, limit_per_type=6)
    best: tuple[float, Optional[PolymarketTokenPair]] = (0.0, None)
    min_score = float(config.POLY_ARB_MATCH_MIN_SCORE)
    for gm in markets:
        pair = api.gamma_market_to_pair(gm)
        if not pair:
            continue
        ev = gm.get("_event_title") or ""
        sc = match_score(kalshi.title, pair.question, ev)
        if sc > best[0]:
            best = (sc, pair)
    if best[1] is not None and best[0] >= min_score:
        return best[1]
    return None


async def _execute_live_two_leg_arbitrage(
    kalshi_bot: Any,
    m: Market,
    pair: PolymarketTokenPair,
    best: LockInOpportunity,
    api: PolymarketAPI,
) -> bool:
    """
    Place Kalshi limit + Polymarket FOK market buy in parallel.
    Returns True if both legs returned without Exception (verify fills in logs).
    """
    leg_usd = float(getattr(config, "POLY_ARB_LIVE_LEG_USD", 2.0))
    leg_cents = int(round(leg_usd * 100.0))

    kalshi_bal = await kalshi_bot.client.get_balance()

    try:
        poly_bal = await api.fetch_collateral_balance_usd()
    except Exception as exc:
        logger.error("Live arb aborted: Polymarket balance check failed: %s", exc)
        return False

    if poly_bal + 1e-9 < leg_usd:
        logger.error(
            "Live arb aborted: Polymarket USDC $%.4f < $%.2f required",
            poly_bal,
            leg_usd,
        )
        return False

    if best.strategy == "K_YES_POLY_NO":
        kalshi_side = "yes"
        price_cents = best.kalshi_yes_ask_cents
        poly_token = pair.no_token_id
    else:
        kalshi_side = "no"
        price_cents = best.kalshi_no_ask_cents
        poly_token = pair.yes_token_id

    if price_cents <= 0:
        logger.error("Live arb aborted: invalid Kalshi limit price %s", price_cents)
        return False

    n_contracts = math.ceil(leg_cents / float(price_cents)) if price_cents > 0 else 0
    kalshi_leg_cents = n_contracts * price_cents
    if n_contracts < 1:
        logger.error(
            "Live arb aborted: cannot size $%.2f Kalshi leg at %d¢/contract (integer contracts)",
            leg_usd,
            price_cents,
        )
        return False

    if kalshi_bal < kalshi_leg_cents:
        logger.error(
            "Live arb aborted: Kalshi balance %d¢ < %d¢ required (%d contracts @ %d¢ for ≥$%.2f leg)",
            kalshi_bal,
            kalshi_leg_cents,
            n_contracts,
            price_cents,
            leg_usd,
        )
        return False

    try:
        api._clob.assert_level_2_auth()
    except Exception as exc:
        logger.error("Live arb aborted: Polymarket L2 auth required (%s)", exc)
        return False

    async def _kalshi_leg() -> OrderResult:
        return await kalshi_bot.client.create_order(
            m.ticker,
            "buy",
            kalshi_side,
            n_contracts,
            order_type="limit",
            price=int(price_cents),
        )

    async def _poly_leg() -> dict[str, Any]:
        return await api.place_market_buy_usd(poly_token, leg_usd)

    t0 = time.perf_counter()
    k_res, p_res = await asyncio.gather(_kalshi_leg(), _poly_leg(), return_exceptions=True)
    completed_at = datetime.now(timezone.utc)
    duration_s = time.perf_counter() - t0

    k_ok = isinstance(k_res, OrderResult)
    p_ok = isinstance(p_res, dict)

    sep = "=" * 78
    block = [
        sep,
        f"{C_LIVE}[LIVE ARBITRAGE EXECUTED]{C_RESET}",
        sep,
        f"Kalshi ticker: {m.ticker}  |  Polymarket slug: {pair.slug}",
        f"Strategy: {best.strategy}  |  edge (pre-fees): ${best.edge_dollars:.6f}/share",
        f"Test sizing: Poly USDC ${leg_usd:.2f}; Kalshi ≥${leg_usd:.2f} (≈{kalshi_leg_cents}¢ for {n_contracts}×{price_cents}¢) — POLY_ARB_LIVE_LEG_USD",
        "",
    ]

    if k_ok:
        kr = k_res
        block.append(
            f"LEG 1 — Kalshi  BUY {kalshi_side.upper()}  count={n_contracts}  limit={price_cents}¢  "
            f"status={kr.status}  filled={kr.filled_count}  remaining={kr.remaining_count}  "
            f"yes_price={kr.yes_price}  order_id={kr.order_id}"
        )
    else:
        block.append(f"LEG 1 — Kalshi  FAILED: {k_res!r}")

    if p_ok:
        block.append(
            f"LEG 2 — Polymarket  BUY market FOK  token={poly_token[:24]}…  USDC=${leg_usd:.2f}  response={p_res}"
        )
    else:
        block.append(f"LEG 2 — Polymarket  FAILED: {p_res!r}")

    block.extend(
        [
            "",
            sep,
            f"{C_DIM}If one leg failed, review positions and hedge manually.{C_RESET}",
            sep,
        ]
    )

    print("\n" + "\n".join(block) + "\n")

    if k_ok and p_ok:
        logger.critical(
            "[LIVE ARBITRAGE EXECUTED] %s × %s Kalshi_order=%s",
            m.ticker,
            pair.slug,
            k_res.order_id,
        )
    else:
        logger.critical(
            "[LIVE ARBITRAGE PARTIAL/FAILED] %s — Kalshi_ok=%s Poly_ok=%s",
            m.ticker,
            k_ok,
            p_ok,
        )

    # Per-leg fill embeds + Kalshi FIFO lots (Polymarket tracked separately from Kalshi book)
    if k_ok and isinstance(k_res, OrderResult):
        kr = k_res
        fc = int(kr.filled_count or n_contracts or 0) or n_contracts
        yp = int(kr.yes_price or price_cents)
        position_lots.apply_kalshi_fill(
            m.ticker,
            "buy",
            kalshi_side,
            fc,
            yp,
            paper=False,
        )
        await notify_trade_fill_discord(
            venue="Kalshi",
            action="buy",
            side=kalshi_side,
            ticker=m.ticker,
            size=fc,
            price_cents=yp,
            total_value_usd=(fc * yp) / 100.0,
            is_paper=False,
        )
    if p_ok and isinstance(p_res, dict):
        await notify_trade_fill_discord(
            venue="Polymarket",
            action="buy",
            side=kalshi_side,
            ticker=m.ticker,
            size=max(1, n_contracts),
            price_cents=None,
            total_value_usd=float(leg_usd),
            is_paper=False,
            poly_slug=pair.slug,
        )

    await notify_arbitrage_live_discord(
        kalshi_ticker=m.ticker,
        poly_slug=pair.slug,
        leg_usd=leg_usd,
        duration_seconds=duration_s,
        completed_at_utc=completed_at,
        kalshi_side=kalshi_side,
        limit_price_cents=int(price_cents),
        n_contracts=n_contracts,
        k_ok=k_ok,
        k_res=k_res,
        p_ok=p_ok,
        p_res=p_res,
    )

    return k_ok and p_ok


async def run_phase0_polymarket_arb(kalshi_bot: Any, candidates: list[Market]) -> None:
    """
    Cross-venue scan. Live two-leg execution when POLY_ARB_SIMULATION_MODE=false
    and not paper trading.
    """
    if not getattr(config, "POLY_ARB_ENABLED", False):
        return

    if not getattr(config, "POLY_ARB_SIMULATION_MODE", True) and getattr(config, "PAPER_TRADING", True):
        logger.warning(
            "POLY_ARB_SIMULATION_MODE=false but PAPER_TRADING=true — cross-venue orders stay simulated "
            "(use --trading-money for live capital)"
        )

    top_k = int(getattr(config, "POLY_ARB_TOP_KALSHI", 5))
    edge_min = float(getattr(config, "POLY_ARB_MIN_LOCKIN_EDGE", 0.003))
    max_probes = int(getattr(config, "POLY_ARB_MAX_GAMMA_REQUESTS_PER_CYCLE", 12))
    live = _arb_live_execution_enabled()

    picks = pick_top_kalshi_markets(
        candidates,
        getattr(kalshi_bot, "_signal_cache", {}),
        top_k,
    )
    if not picks:
        logger.info(
            "  🌐 PHASE 0 (cross-venue): skip — no Kalshi candidates in queue (empty tier pool)"
        )
        return

    manual = get_kalshi_polymarket_map()
    api = PolymarketAPI()
    probe_list = picks[: max(1, max_probes)]

    mode_lbl = "LIVE (real orders)" if live else "SIMULATION"
    logger.info(
        "  🌐 PHASE 0 (cross-venue): scanning top %d Kalshi market(s) vs Polymarket CLOB [%s]",
        len(probe_list),
        mode_lbl,
    )

    for m in probe_list:
        k_yes, k_no = await _kalshi_best_yes_no_asks(kalshi_bot.client, m.ticker)
        if k_yes is None or k_no is None:
            continue

        pair = await _resolve_polymarket_pair(api, m, manual)
        if not pair:
            logger.debug("No Polymarket match for %s", m.ticker)
            continue

        py, pn = await api.fetch_both_sides(pair.yes_token_id, pair.no_token_id)
        cands = _lockin_candidates(k_yes, k_no, py, pn)
        if not cands:
            continue
        best = max(cands, key=lambda x: x.edge_dollars)
        if best.edge_dollars < edge_min:
            continue

        best.kalshi_ticker = m.ticker
        best.poly_slug = pair.slug
        best.poly_question = pair.question

        if live:
            await _execute_live_two_leg_arbitrage(kalshi_bot, m, pair, best, api)
            return

        line = (
            f"{C_ARB}[ARBITRAGE FOUND]{C_RESET} {C_GAIN}cross-venue lock-in (simulation){C_RESET}\n"
            f"  Kalshi: {m.ticker}  |  Polymarket slug: {pair.slug}\n"
            f"  Strategy: {best.strategy}  |  edge ≈ ${best.edge_dollars:.4f}/share ({best.edge_dollars*100:.2f}¢) pre-fees\n"
            f"  Kalshi YES ask {best.kalshi_yes_ask_cents}¢  NO ask {best.kalshi_no_ask_cents}¢  "
            f"|  Poly YES ask {best.poly_yes_ask}  NO ask {best.poly_no_ask}\n"
        )
        if best.strategy == "K_YES_POLY_NO":
            line += (
                f"  Math: buy Kalshi YES @ {best.kalshi_yes_ask_cents}¢ (${best.kalshi_yes_ask_cents/100:.4f}) + "
                f"buy Polymarket NO @ ${best.poly_leg_dollars:.4f} → pay ${best.total_cost_dollars:.4f} for $1.00 payout\n"
            )
        else:
            line += (
                f"  Math: buy Kalshi NO @ {best.kalshi_no_ask_cents}¢ (${best.kalshi_no_ask_cents/100:.4f}) + "
                f"buy Polymarket YES @ ${best.poly_leg_dollars:.4f} → pay ${best.total_cost_dollars:.4f} for $1.00 payout\n"
            )
        line += f"  {C_DIM}(Set POLY_ARB_SIMULATION_MODE=false + live trading for real two-leg execution){C_RESET}"

        print(f"\n{line}\n")
        logger.warning(
            "[ARBITRAGE FOUND] %s × %s edge=$%.4f strategy=%s (simulation only)",
            m.ticker,
            pair.slug,
            best.edge_dollars,
            best.strategy,
        )
