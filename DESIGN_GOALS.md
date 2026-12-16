# KalshiBot — Design Goals & Redesign Principles

**Versioning:** ship label lives in `config.VERSION` (e.g. 4.9.x). This document describes the **v2-era** safety redesign goals; they still apply to later releases.

**Primary goal:** Preserve capital and only risk money when the system has demonstrated an edge in paper and is run under strict controls.

---

## Goals (In Order)

1. **Do not lose money by mistake.**  
   No live trading by default. No single bug (news, sizing, multi-process) should be able to burn a large fraction of balance.

2. **Prove behavior in paper before live.**  
   Paper mode must be the only mode until explicitly switched. Paper must use cheap model (Haiku) and log all signals and orders. Outcomes (resolved PnL) must be recorded so we can measure win rate and edge.

3. **One process, one budget.**  
   Only one bot process may run. API cost must be predictable (paper ~$1.50/day, live ~$18/day) and not multiplied by duplicate instances.

4. **Improve from outcomes.**  
   The system should use resolved trades (win/loss, PnL) to adjust agent weights or thresholds over time. Without outcome logging, the bot cannot learn or be tuned.

5. **Transparent operation.**  
   Operators get hourly status (Discord). Logs and runbook make it clear how to start, stop, and what each mode does.

---

## Redesign Based on These Goals

### 1. Safety and Mode

- **Default:** Paper. Live only via explicit `--trading-money` and clear startup banner.
- **Model:** Paper → Haiku. Live → Sonnet. Set in code from mode, not only from .env.
- **Caps:** Hard per-trade limits (e.g. 5 contracts at &lt;10¢). No “aggression” bypass that can override caps.
- **News:** Do not use news to set probability to a fixed 0.99. Crypto price markets must not use news confirmation at all.

### 2. Data and Learning

- **Outcome pipeline:** When a market resolves, record outcome (YES/NO win, PnL) linked to the order. Populate `outcomes` from Kalshi or a manual/scheduled reconciliation step.
- **Feedback loop:** Use outcome history to:
  - Update agent weights (e.g. down-weight an agent that is consistently wrong), and/or
  - Tune thresholds (MIN_EDGE, CONVICTION) from paper or small live runs.
- **No “training” in the sense of LLM fine-tuning** unless explicitly added later; “redesign” here means outcome-driven parameter and weight updates.

### 3. Single Process and Cost

- **Single instance:** Lock file + runbook. Wrapper (`run_paper_24h.py`) runs one child; restart on crash, no second concurrent bot.
- **Cost control:** Paper = Haiku + stat pre-filter + evaluation caps (e.g. max 25 Tier 3 per cycle). Live = Sonnet when real money is at risk.

### 4. Clarity for Operators

- **Runbook (RUNBOOK.md):** One-page do/don’t, how to start/stop, what to check.
- **Post-mortem (POST_MORTEM.md):** What went wrong and what was fixed.
- **This doc (DESIGN_GOALS.md):** Why the system is built this way and how future changes should align.

---

## What “Redesign” Means in Practice

- **Already done:** Safety fixes (news, caps, model choice, single process, hourly Discord, 24h runner).
- **Next steps for a full redesign:**
  1. **Outcome logging:** Resolve every closed position (Kalshi API or cron job) and write to `outcomes`. Ensure every order can be linked to an outcome.
  2. **Weight/tuning from outcomes:** Periodically (e.g. daily or after N resolved trades) compute which agents were closest to actual outcomes; adjust consensus weights or thresholds from that.
  3. **Optional:** Few-shot “recent similar trades” in the prompt so the model sees past wins/losses for similar markets.
  4. **Optional:** Separate “paper balance” and “live balance” in config and UI so the operator always knows which wallet is in use.

The codebase is now aligned with goals 1, 3, and 5. Goals 2 and 4 are partially met (paper-first, logging of signals/orders); full outcome logging and weight/tuning complete the redesign.

---

*Use this document to judge any future change: does it preserve capital, enforce paper-first, single process, and outcome-driven improvement?*
