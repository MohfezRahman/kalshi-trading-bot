import asyncio
from kalshi_api import KalshiClient

async def main():
    client = KalshiClient()
    print("Fetching ALL open events to find Crypto...")
    
    all_events = []
    cursor = ""
    for i in range(10): # Fetch up to 2000 events
        events, cursor = await client.get_events(limit=200, status="open", cursor=cursor)
        if not events:
            break
        all_events.extend(events)
        if not cursor:
            break
            
    print(f"Total events fetched: {len(all_events)}")
    
    crypto_events = []
    _KWS = ["BITCOIN", "ETHEREUM", "SOLANA", "BTC", "ETH", "SOL", "UPDOWN"]
    for e in all_events:
        title = e.get("title", "").upper()
        ticker = e.get("event_ticker", "")
        
        words = title.replace("/", " ").replace("-", " ").split()
        is_crypto = any(kw in words for kw in _KWS) or any(full_kw in title for full_kw in ["BITCOIN", "ETHEREUM", "SOLANA"]) or "UPDOWN" in ticker
        
        if is_crypto:
            crypto_events.append(e)
            print(f"Found Crypto: {ticker} | {e.get('title')}")
            
    if not crypto_events:
        print("Still no crypto events found.")
        # Print a sample of non-MVE looking tickers
        sample_non_mve = [e.get("event_ticker") for e in all_events if not e.get("event_ticker", "").startswith("KXMVE")][:10]
        print(f"Sample non-MVE tickers: {sample_non_mve}")

if __name__ == "__main__":
    asyncio.run(main())
