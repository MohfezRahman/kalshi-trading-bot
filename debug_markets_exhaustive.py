import asyncio
from kalshi_api import KalshiClient

async def main():
    client = KalshiClient()
    print("Searching for any Crypto in /markets paginated...")
    
    cursor = ""
    found = 0
    total = 0
    for i in range(10): # Fetch up to 10000 markets
        markets, cursor = await client.get_markets(limit=1000, status="open", cursor=cursor)
        if not markets:
            break
        total += len(markets)
        for m in markets:
            if any(c in m.ticker.upper() for c in ("BTC", "ETH", "SOL", "UPDOWN")):
                found += 1
                if found <= 5:
                    print(f"Found Crypto Market: {m.ticker}")
        if not cursor:
            break
            
    print(f"Total markets scanned: {total}")
    print(f"Total crypto found: {found}")

if __name__ == "__main__":
    asyncio.run(main())
