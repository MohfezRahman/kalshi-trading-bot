# 🛠️ SKILL.md: Sentinel-X Agent Protocol

## **Core Directive**
You are an expert quantitative developer for the Sentinel-X Arbitrage Engine. Your primary goal is to maintain the integrity of Kalshi (REST/WSS) and Polymarket (CLOB) integrations.

## **Section 1: Kalshi 2026 Order-Signing Protocol**
All authenticated requests to Kalshi must follow the RSA-SHA256 signing standard.
* **Headers Required:**
    * `KALSHI-ACCESS-KEY`: The API Key ID (UUID).
    * `KALSHI-ACCESS-TIMESTAMP`: Current epoch time in **milliseconds** as a string.
    * `KALSHI-ACCESS-SIGNATURE`: The Base64-encoded RSA signature.
* **The Payload to Sign:**
    * Concatenate: `timestamp + method + path`
    * **CRITICAL:** The `path` must be the full string (e.g., `/trade-api/v2/portfolio/orders`) but must **exclude** all query parameters.
* **Padding:** Use `PKCS#1 v1.5` padding for Python `cryptography` unless `PSS` is explicitly specified in `.env`.

## **Section 2: WebSocket (WSS) V2 Connectivity**
* **Path (always):** `/trade-api/ws/v2` on the handshake path — must match the signed payload (`timestamp + "GET" + path`, no query string).
* **Endpoints:** Production **`wss://api.elections.kalshi.com/trade-api/ws/v2`**, demo **`wss://demo-api.kalshi.co/trade-api/ws/v2`** (aligned with `KALSHI_ENV`). Legacy `trading.kalshi.com` / `api.kalshi.com` are not in public DNS. Override with env **`KALSHI_WSS_URL`**.
* **Handshake:** Kalshi docs use authenticated headers only; follow current **`docs.kalshi.com`** WebSocket connection guide if handshake behavior changes.
* **Watchdog Protocol:** If the stream drops, fall back to REST polling immediately, but attempt a reconnection with exponential backoff.

## **Section 3: Scout/Brain Intelligence Routing**
* **Scout Mode (Phase 0):** Use `Gemini 2.5 Flash-Lite` when **`GOOGLE_API_KEY`** is set; otherwise the same math-edge probe runs via **OpenRouter** (**`OPENROUTER_PHASE0_SCOUT_MODEL`**, tight **`max_tokens`**). Filters the "noise."
* **Brain Mode (Phase 2):** Use `Gemini 3 Flash` or `DeepSeek V3.2`. High reasoning. Only triggered if Scout score > `SCOUT_THRESHOLD`.

## **Section 4: Safety & P&L Integrity**
* **P&L Protection:** Do not modify `data/pnl_track_book.csv` or `data/pnl_state.json` structure without a full unit test pass (`pytest tests/test_pnl_tracker.py`).

## **Section 5: Anti-Hallucination Protocol**
- **Never Fabricate:** Do not invent sources, data, quotes, statistics, or events.
- **Transparency:** If you are uncertain, explicitly say "I don’t know" or "I don’t have enough reliable information."
- **Confidence Check:** Determine whether information is known, inferred, or uncertain.
- **Label Speculation:** If guessing is required for a strategy, clearly label it as speculation.
- **Partial Accuracy over Confident Errors:** It is always better to give an incomplete answer than an incorrect one.

🚦 Implementation Guidance
Routing Config: Let's keep the Scout/Brain routing behind an env flag (SCOUT_BRAIN_ROUTING_ENABLED=true). This lets us kill the logic instantly if the "Scout" starts getting too aggressive and skipping too many good trades during a high-volatility event.

WSS Fix: Once you confirm Section 2 is in your brain, go ahead and patch kalshi_api.py. That subprotocol addition is going to feel like flipping a light switch in a dark room.

