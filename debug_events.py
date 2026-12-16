import asyncio
from kalshi_api import KalshiClient

async def main():
    client = KalshiClient()
    print("Exploring /events on PROD...")
    
    # Fetch events
    events, _ = await client.get_events(limit=200, status="open")
    print(f"Events fetched: {len(events)}")
    
    crypto_events = []
    for e in events:
        title = e.get("title", "").upper()
        if any(kw in title for kw in ["BTC", "BITCOIN", "ETH", "ETHEREUM", "SOL", "SOLANA"]):
            crypto_events.append(e)
            print(f"Found Crypto Event: {e.get('ticker')} - {e.get('title')}")
            
if __name__ == "__main__":
    asyncio.run(main())
