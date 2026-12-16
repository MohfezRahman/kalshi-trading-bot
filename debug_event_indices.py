import asyncio
from kalshi_api import KalshiClient

async def main():
    client = KalshiClient()
    print("Fetching ALL open events and tracking index...")
    
    all_events = []
    cursor = ""
    for i in range(10): 
        events, cursor = await client.get_events(limit=200, status="open", cursor=cursor)
        if not events:
            break
        all_events.extend(events)
        if not cursor:
            break
            
    _KWS = ["BITCOIN", "ETHEREUM", "SOLANA", "BTC", "ETH", "SOL", "UPDOWN"]
    for idx, e in enumerate(all_events):
        title = e.get("title", "").upper()
        ticker = e.get("event_ticker", "")
        
        words = title.replace("/", " ").replace("-", " ").split()
        is_crypto = any(kw in words for kw in _KWS) or any(full_kw in title for full_kw in ["BITCOIN", "ETHEREUM", "SOLANA"]) or any(p in ticker for p in ("KXBTC", "KXETH", "KXSOL", "KXUPDOWN"))
        
        if is_crypto:
            print(f"Index {idx:4} | Found: {ticker} | {e.get('title')}")

if __name__ == "__main__":
    asyncio.run(main())
