import asyncio
from kalshi_api import KalshiClient

async def main():
    client = KalshiClient()
    print("Exploring /events on PROD (V2)...")
    
    # Fetch events
    events, _ = await client.get_events(limit=200, status="open")
    
    crypto_events = []
    _KWS = ["BITCOIN", "ETHEREUM", "SOLANA", "BTC", "ETH", "SOL"]
    for e in events:
        ticker = e.get("event_ticker", e.get("ticker", ""))
        title = e.get("title", "").upper()
        
        # Exact word match for short symbols
        words = title.replace("/", " ").replace("-", " ").split()
        is_crypto = any(kw in words for kw in _KWS) or any(full_kw in title for full_kw in ["BITCOIN", "ETHEREUM", "SOLANA"])
        
        if is_crypto:
            crypto_events.append(e)
            print(f"CRYPTO EVENT: {ticker} | Title: {e.get('title')}")
            
    if not crypto_events:
        print("No crypto events found in top 200.")
        print(f"Sample titles: {[e.get('title') for e in events[:5]]}")

if __name__ == "__main__":
    asyncio.run(main())
