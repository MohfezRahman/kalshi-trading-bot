import asyncio
import httpx

async def main():
    # Try standard API for UPDOWN
    url = "https://api.kalshi.com/trade-api/v2/markets?limit=1000&ticker_prefix=KXBT"
    print(f"Checking {url}...")
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(url)
            print(f"Status: {resp.status_code}")
            if resp.status_code == 200:
                markets = resp.json().get("markets", [])
                print(f"Found {len(markets)} BTC markets")
    except Exception as e:
        print(f"Error: {e}")

if __name__ == "__main__":
    asyncio.run(main())
