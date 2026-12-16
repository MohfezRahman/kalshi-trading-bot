# Post-Mortem: Kalshi Bot Incident (Mar 2026) — v1 → v2

**Total impact:** ~$400 (trading losses + API/services).  
**Period:** Prior to and through March 14, 2026.

---

## What Happened

1. **Live trading when paper was intended**  
   The bot was run in live mode (real Kalshi balance). Trades executed against real money; balance dropped from ~$73 to ~$30 in a short period.

2. **News system produced false “confirmed” signals**  
   A headline like *"BitFuFu to Report Full Year 2025 Financial Results on March 20, 2026"* was matched to crypto price markets (e.g. *"Will ETH daily high exceed $2,819?"*) because of shared date/entity tokens. The system then:
   - Set consensus score to **0.99** (hardcoded)
   - Unlocked **500-contract** sizing and **20% crypto chest** “news aggression”
   - Placed large orders (e.g. 295 contracts at 2¢) on very low-probability outcomes.  
   ETH was ~$2,078; $2,819 in 6 days was extremely unlikely. Those positions lost.

3. **AI had no real price context**  
   Crypto agents were not given live spot prices. They guessed probabilities without knowing current BTC/ETH levels or distance to strike, so “edge” was often illusory.

4. **Multiple bot instances**  
   Several `bot.py` processes ran at once (different terminals/restarts). Each made full API usage. Cost was multiplied (e.g. ~3×), and behavior was undefined.

5. **No outcome feedback**  
   Resolved trades were not consistently logged (e.g. `outcomes` table empty). The system could not learn from wins/losses or adjust.

6. **Static agents added no edge**  
   Risk and Arbitrage agents effectively echoed market mid-price with high weight. They did not improve decisions.

---

## Root Causes (Summary)

| Cause | Effect |
|-------|--------|
| News confirmation logic too loose; score overwritten to 0.99 | Large, low-probability orders |
| No real-time crypto prices in prompts | Wrong probability and edge estimates |
| News aggression bypass (500 contracts, 20% chest) | Oversized exposure on single “signal” |
| Cheap-shot filter based on cost, bypassable | 295 × 2¢ order allowed |
| Multiple processes, no strict single-instance enforcement | 3×+ API cost and duplicate logic |
| Paper vs live model not enforced by CLI | Sonnet used in paper (expensive); Haiku possible in live (weaker) |
| No outcome logging / training loop | No learning from results |

---

## Fixes Applied (Mar 2026)

- **News:** Crypto price markets (KXBTCD, KXETHD, etc.) never use news confirmation. News boost is a bounded +0.10 to score (max 0.90). News aggression block removed (no 500-contract / 20% chest unlock).
- **Safety:** Cheap-shot hard cap: max 5 contracts at &lt;10¢. Min market price 8¢, max 88¢. MIN_EDGE_TIER01 12%, RTI_BYPASS 0.82. KXBTCD/KXETHD treated as Tier 2 (no RTI bypass).
- **Intelligence:** Live BTC/ETH/SOL (etc.) prices from CoinGecko in every crypto prompt. Log-normal statistical baseline for crypto. Risk/Arbitrage agents use real spread and orderbook logic instead of echoing mid.
- **Cost:** Paper mode forces Haiku; live mode forces Sonnet. Single-process discipline; `run_paper_24h.py` runs one child and restarts it until 24h.
- **Operations:** Hourly Discord status. 24h runner with auto-restart. Lock file and process checks to avoid duplicate runs.

---

## Lessons

1. **Paper must be default and explicit.** Live should require an explicit flag and show a clear banner.
2. **External “confirmation” (e.g. news) must be tightly scoped.** Date/entity keyword matches are not enough; crypto price outcomes cannot be confirmed by company earnings.
3. **One process, one budget.** Enforce single instance (lock + docs) and model choice (paper = Haiku, live = Sonnet).
4. **Log outcomes.** Without resolved PnL and win/loss, the system cannot be tuned or “trained.”
5. **Cap exposure by contract count and price.** Cost-based caps can be bypassed; hard per-trade limits (e.g. 5 contracts under 10¢) are safer.

---

*Document created Mar 2026 after incident review. Remediation released as KalshiBot v2.0.0.*
