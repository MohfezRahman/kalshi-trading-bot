"""
model_router.py — Sentinel-X Scout/Brain routing (dual-tier evaluation).

Objective:
- Phase 0 (Scout): Flash-Lite math-edge via direct Gemini when keyed, else OpenRouter (`OPENROUTER_PHASE0_SCOUT_MODEL`).
- Phase 2 (Brain): Gemini 3 Flash (or DeepSeek V3.2 fallback) for final execution analysis.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

import config
from agents import BaseAgent, ClaudeValidator, gemini_sniper_scan_mathematical_edge
from agents import ConsensusResult
from arb_agent import get_kalshi_polymarket_map
from kalshi_api import Market, OrderBook
from polymarket_api import PolymarketAPI

logger = logging.getLogger(__name__)


def _env_bool(key: str, default: bool = True) -> bool:
    raw = os.getenv(key)
    if raw is None or str(raw).strip() == "":
        return default
    v = str(raw).strip().strip("'\"").lower()
    return v in ("true", "1", "yes")


def _extract_probability(text: str, default: float = 0.5) -> float:
    """
    Extract a [0,1] probability from a model response.
    Never assume the format is correct; fall back conservatively.
    """
    s = (text or "").strip()
    if not s:
        return default
    match = re.search(r"\"probability\"\s*:\s*([0-9.]+)", s)
    if match:
        try:
            prob = float(match.group(1))
            return max(0.0, min(1.0, prob))
        except Exception:
            return default
    # Fallback: first float token that looks like 0.x or 1.0
    m2 = re.search(r"\b(0?\.\d+|1\.0+|0|1)\b", s)
    if m2:
        try:
            prob = float(m2.group(1))
            return max(0.0, min(1.0, prob))
        except Exception:
            return default
    return default


@dataclass(frozen=True)
class _ScoutResult:
    edge: float
    prob_yes: float
    implied_yes: float
    side: str  # "yes" | "no"
    conviction: float  # probability of side winning in [0,1]
    source: str = "llm"  # "llm" | "math"


class ModelRouter:
    """
    Orchestrates dual-tier evaluation:
    - Scout: fast Gemini 2.5 Flash-Lite probability/edge
    - Brain: Gemini 3 Flash / DeepSeek fallback to produce final prob_yes

    Notes:
    - Routing can be disabled instantly via `SCOUT_BRAIN_ROUTING_ENABLED=false`.
    - Claude verification remains in-scope only when the legacy ConsensusEngine path is used;
      to keep this router tight (and reduce code churn), this router performs Scout->Brain only
      and returns a ConsensusResult suitable for bot sizing/edge gates.
    """

    def __init__(self, fallback_consensus_engine: Any = None) -> None:
        self._fallback = fallback_consensus_engine
        self.enabled = _env_bool("SCOUT_BRAIN_ROUTING_ENABLED", True)
        self.scout_threshold = float(
            os.getenv(
                "SCOUT_THRESHOLD",
                str(getattr(config, "GEMINI_PRESCREEN_THRESHOLD", 0.85)),
            )
        )
        # Brain model: SKILL.md Section 3 — Gemini 3 Flash (default model id string
        # can be overridden via GEMINI_3_FLASH_MODEL).
        self.brain_model = os.getenv("GEMINI_3_FLASH_MODEL", "gemini-3-flash")
        self._claude = ClaudeValidator()
        self._base_agent = BaseAgent()

    async def _scout(self, market: Market) -> Optional[_ScoutResult]:
        # ── Logic-first Scout (Zero-Latency crypto arb filter) ─────────────────
        # For mapped KXBTC/KXETH markets, bypass the LLM and compute edge using:
        #   Kalshi mid (YES) vs Polymarket mid (YES), from top-of-book.
        # If edge > 5% → "Phase0 Scout SUCCESS" immediately.
        # If edge > 10% → caller can fast-submit (skip Brain) for the 500ms window.
        t_upper = (market.ticker or "").upper()
        if t_upper.startswith(("KXBTC", "KXETH")):
            try:
                m = get_kalshi_polymarket_map()
                entry = m.get(market.ticker) or m.get(t_upper)
                slug = ""
                mid = ""
                if isinstance(entry, dict):
                    slug = str(entry.get("slug") or entry.get("poly_slug") or "").strip()
                    mid = str(entry.get("gamma_market_id") or entry.get("gamma_id") or "").strip()
                if slug or mid:
                    t0 = time.perf_counter()
                    api = PolymarketAPI()
                    g = await (api.gamma_market_by_slug(slug) if slug else api.gamma_market_by_numeric_id(mid))
                    pair = api.gamma_market_to_pair(g or {}) if isinstance(g, dict) else None
                    if pair:
                        y, _n = await api.fetch_both_sides(pair.yes_token_id, pair.no_token_id)
                        # Polymarket YES mid probability in dollars.
                        if y.best_bid is not None and y.best_ask is not None:
                            poly_mid_yes = 0.5 * (float(y.best_bid) + float(y.best_ask))
                        else:
                            poly_mid_yes = float(y.best_ask if y.best_ask is not None else (y.best_bid or 0.0))

                        # Kalshi YES mid implied probability from market snapshot (WSS-refreshed).
                        k_mid_yes = 0.5 * (float(market.yes_bid) + float(market.yes_ask)) / 100.0
                        edge = abs(poly_mid_yes - k_mid_yes)
                        if edge > 0.05:
                            # Interpret the higher mid as the winning side (buy that leg on Kalshi).
                            side = "yes" if poly_mid_yes > k_mid_yes else "no"
                            # For the sniper: translate direction into an extreme probability so we
                            # clear the conviction threshold and can fast-submit.
                            prob_yes = 0.99 if side == "yes" else 0.01
                            implied_yes = market.yes_ask / 100.0
                            conviction = prob_yes if side == "yes" else (1.0 - prob_yes)
                            dt_ms = (time.perf_counter() - t0) * 1000.0
                            logger.info(
                                "[SNIPER] Math-Path SUCCESS %s — edge=%.3f poly_mid_yes=%.3f kalshi_mid_yes=%.3f (%.0fms)",
                                market.ticker,
                                edge,
                                poly_mid_yes,
                                k_mid_yes,
                                dt_ms,
                            )
                            return _ScoutResult(
                                edge=edge,
                                prob_yes=prob_yes,
                                implied_yes=implied_yes,
                                side=side,
                                conviction=conviction,
                                source="math",
                            )
            except Exception as exc:
                logger.debug("[SNIPER] Math-Path scout skipped for %s: %s", market.ticker, exc)

        scout = await gemini_sniper_scan_mathematical_edge(market)
        if scout is None:
            return None
        edge, prob_yes = float(scout[0]), float(scout[1])
        implied_yes = market.yes_ask / 100.0
        side = "yes" if prob_yes > implied_yes else "no"
        conviction = prob_yes if side == "yes" else (1.0 - prob_yes)
        return _ScoutResult(
            edge=edge,
            prob_yes=prob_yes,
            implied_yes=implied_yes,
            side=side,
            conviction=conviction,
            source="llm",
        )

    def _action_from_prob_yes(self, prob_yes: float, market: Market) -> tuple[str, str, int]:
        """
        Mirror agents.ConsensusEngine._action_from_score:
        score is YES-win probability.
        """
        thresh = float(getattr(config, "CONVICTION_THRESHOLD", 0.60))
        if prob_yes >= thresh:
            return "buy_yes", "yes", market.yes_ask
        if (1.0 - prob_yes) >= thresh:
            return "buy_no", "no", 100 - market.yes_bid
        return "skip", "yes", market.yes_ask

    async def _brain_prob_yes(self, market: Market, orderbook: Optional[OrderBook], *, scout: _ScoutResult) -> tuple[float, dict[str, float], dict[str, str], str]:
        """
        Ask Brain model for final YES-win probability.
        Returns (prob_yes, agent_scores, agent_reasoning, inference_source).
        """
        # Brain is primarily Gemini 3 Flash; if Gemini is unavailable, fall back to DeepSeek
        # (OpenRouter → httpx path) to keep routing functional.

        ob_line = ""
        if orderbook and getattr(orderbook, "yes_bids", None) and getattr(orderbook, "yes_asks", None):
            try:
                bid0 = orderbook.yes_bids[0][0] if orderbook.yes_bids else None
                ask0 = orderbook.yes_asks[0][0] if orderbook.yes_asks else None
                ob_line = f" ob_top_yes_bid={bid0} ob_top_yes_ask={ask0}"
            except Exception:
                ob_line = ""

        implied_yes = scout.implied_yes
        system = (
            f"ticker={market.ticker} title={market.title!r} "
            f"yes_bid={market.yes_bid} yes_ask={market.yes_ask} implied_yes={implied_yes:.4f}{ob_line} "
            f'json_only={{"probability":0.xx}} skeptical YES_prob_[0,1]'
        )

        # We do not pass user_prompt content (system-only mode); Gemini/OpenRouter expects a non-empty user.
        user_prompt = ""

        # 1) Gemini Brain attempt (credential merged in config from GEMINI_API_KEY / GOOGLE_API_KEY)
        if bool(getattr(config, "GOOGLE_API_KEY", "").strip()) and self.brain_model:
            try:
                text = await self._base_agent._call_gemini(system, user_prompt, model=self.brain_model)
                prob_yes = _extract_probability(text, default=0.5)
                agent_scores = {"brain_prob_yes": prob_yes, "scout_conviction": scout.conviction}
                agent_reasoning = {"brain": (text or "")[:220], "scout_edge": f"{scout.edge:.4f}"}
                return prob_yes, agent_scores, agent_reasoning, "GEMINI_BRAIN_ROUTER"
            except Exception as exc:
                logger.warning("[MODEL_ROUTER] Gemini brain failed (%s) — falling back to DeepSeek", exc)

        # 2) DeepSeek fallback (OpenRouter backup path)
        text = await BaseAgent._call_deepseek_backup(system, user_prompt)
        prob_yes = _extract_probability(text, default=0.5)
        agent_scores = {"brain_prob_yes": prob_yes, "scout_conviction": scout.conviction}
        agent_reasoning = {"brain": (text or "")[:220], "scout_edge": f"{scout.edge:.4f}"}
        return prob_yes, agent_scores, agent_reasoning, "DEEPSEEK_BRAIN_ROUTER"

    async def evaluate(
        self,
        market: Market,
        orderbook: Optional[OrderBook] = None,
        mode: str = "normal",
        groq_edge_threshold: Optional[float] = None,  # kept for compatibility
    ) -> ConsensusResult:
        """
        Router entrypoint. When disabled, delegate to fallback_consensus_engine.
        When enabled:
          - Scout via Gemini 2.5 Flash-Lite
          - If scout conviction < SCOUT_THRESHOLD: SKIP (no Brain call)
          - Else: Brain via Gemini 3 Flash (final prob_yes)
        """
        if not self.enabled:
            if self._fallback is None:
                raise RuntimeError("ModelRouter disabled but no fallback consensus engine provided")
            return await self._fallback.evaluate(market, orderbook, mode=mode, groq_edge_threshold=groq_edge_threshold)

        # Phase 0: Scout (direct Gemini when configured, else OpenRouter — see agents.gemini_sniper_scan_mathematical_edge)
        logger.info(
            "[MODEL_ROUTER] Phase0 Scout (Flash-Lite via Gemini or OpenRouter) for %s",
            market.ticker,
        )
        scout = await self._scout(market)
        if scout is None:
            has_g = bool(getattr(config, "GOOGLE_API_KEY", "").strip())
            has_or = bool(getattr(config, "OPENROUTER_API_KEY", "").strip())
            if not has_g and not has_or:
                logger.warning(
                    "[MODEL_ROUTER] Scout unavailable for %s — no GOOGLE_API_KEY and no OPENROUTER_API_KEY; falling back to legacy ConsensusEngine",
                    market.ticker,
                )
            elif not has_g and has_or:
                logger.warning(
                    "[MODEL_ROUTER] Scout unavailable for %s — OpenRouter Phase0 Scout returned None; falling back to legacy ConsensusEngine",
                    market.ticker,
                )
            else:
                logger.warning(
                    "[MODEL_ROUTER] Scout unavailable for %s — falling back to legacy ConsensusEngine",
                    market.ticker,
                )
            if self._fallback is None:
                # Defensive: if no fallback, return a conservative skip.
                action, side, price = "skip", "yes", market.yes_ask
                return ConsensusResult(
                    ticker=market.ticker,
                    action=action,
                    consensus_score=0.5,
                    agent_scores={"scout_unavailable": 0.5},
                    agent_reasoning={"scout_unavailable": "Gemini scout returned None"},
                    recommended_side=side,
                    recommended_price=price,
                    inference_source="MODEL_ROUTER",
                    decision_tag="[ROUTER SCOUT NONE]",
                    validator="gemini",
                    gemini_score=None,
                    claude_score=None,
                )
            return await self._fallback.evaluate(market, orderbook, mode=mode, groq_edge_threshold=groq_edge_threshold)

        logger.info(
            "[MODEL_ROUTER] Phase0 Scout SUCCESS %s — prob_yes=%.3f edge=%.3f implied_yes=%.3f conviction=%.3f (thr=%.3f)",
            market.ticker, scout.prob_yes, scout.edge, scout.implied_yes, scout.conviction, self.scout_threshold,
        )
        # Fast-submit path: if the logic-first scout sees an undeniable edge, skip Brain entirely.
        if scout.source == "math" and scout.edge >= 0.10:
            action, side, price = self._action_from_prob_yes(scout.prob_yes, market)
            return ConsensusResult(
                ticker=market.ticker,
                action=action,
                consensus_score=scout.prob_yes,
                agent_scores={"scout_prob_yes": scout.prob_yes, "math_edge": scout.edge},
                agent_reasoning={
                    "scout": f"[MATH-SNIPER] Math-Path edge={scout.edge:.3f} >= 0.10 — fast-submit (skip Brain)"
                },
                recommended_side=side,
                recommended_price=price,
                inference_source="MODEL_ROUTER",
                decision_tag="[MATH-SNIPER]",
                validator="math",
                gemini_score=None,
                claude_score=None,
                judgment_size_multiplier=1.0,
            )
        if scout.conviction < self.scout_threshold:
            action, side, price = "skip", scout.side, (market.yes_ask if scout.side == "yes" else (100 - market.yes_bid))
            return ConsensusResult(
                ticker=market.ticker,
                action=action,
                consensus_score=scout.prob_yes,
                agent_scores={"scout_prob_yes": scout.prob_yes},
                agent_reasoning={"scout": f"conviction {scout.conviction:.3f} < {self.scout_threshold:.3f}; skip Brain"},
                recommended_side=side,
                recommended_price=price,
                inference_source="MODEL_ROUTER",
                decision_tag="[ROUTER SCOUT SKIP]",
                validator="gemini",
                gemini_score=scout.prob_yes,
                claude_score=None,
                judgment_size_multiplier=1.0,
            )

        # Phase 2: Brain
        logger.info(
            "[MODEL_ROUTER] Phase2 Brain (Gemini 3 Flash / fallback) for %s using model=%r",
            market.ticker,
            self.brain_model,
        )
        try:
            prob_yes, agent_scores, agent_reasoning, inference_source = await self._brain_prob_yes(
                market, orderbook, scout=scout
            )
        except Exception as exc:
            logger.warning("[MODEL_ROUTER] Brain failed for %s: %s — falling back to legacy ConsensusEngine", market.ticker, exc)
            if self._fallback is None:
                action, side, price = self._action_from_prob_yes(0.5, market)
                return ConsensusResult(
                    ticker=market.ticker,
                    action=action,
                    consensus_score=0.5,
                    agent_scores={"brain_failed": 1.0},
                    agent_reasoning={"brain_failed": str(exc)[:120]},
                    recommended_side=side,
                    recommended_price=price,
                    inference_source="MODEL_ROUTER",
                    decision_tag="[ROUTER BRAIN FAILED]",
                    validator="gemini",
                    gemini_score=None,
                    claude_score=None,
                )
            return await self._fallback.evaluate(market, orderbook, mode=mode, groq_edge_threshold=groq_edge_threshold)

        action, side, price = self._action_from_prob_yes(prob_yes, market)

        # Optional: Claude second-opinion gate (keeps existing safety structure).
        claude_score: Optional[float] = None
        if (not config.GEMINI_ONLY_MODE) and getattr(config, "ANTHROPIC_API_KEY", ""):
            try:
                claude_score = await self._claude.validate(market, prob_yes, agent_reasoning)
            except Exception as exc:
                logger.warning("[MODEL_ROUTER] Claude validation failed for %s: %s — keeping Brain output", market.ticker, exc)

        if claude_score is not None:
            combined = prob_yes * 0.60 + claude_score * 0.40
            action, side, price = self._action_from_prob_yes(combined, market)
            decision_tag = "[ROUTER CLAUDE VERIFIED]" if action != "skip" else "[ROUTER CLAUDE REJECTED]"
            consensus_score = combined
        else:
            decision_tag = "[ROUTER BRAIN]"
            consensus_score = prob_yes

        return ConsensusResult(
            ticker=market.ticker,
            action=action,
            consensus_score=consensus_score,
            agent_scores={
                **agent_scores,
                "scout_edge": scout.edge,
                "scout_conviction": scout.conviction,
            },
            agent_reasoning={
                **agent_reasoning,
                "scout": f"conviction={scout.conviction:.3f} thr={self.scout_threshold:.3f}",
            },
            recommended_side=side,
            recommended_price=price,
            inference_source=inference_source,
            decision_tag=decision_tag,
            validator="gemini" if claude_score is None else "claude",
            gemini_score=prob_yes,
            claude_score=claude_score,
            judgment_size_multiplier=1.0,
        )

