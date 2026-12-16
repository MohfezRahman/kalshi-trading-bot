import asyncio
from kalshi_api import KalshiClient

async def main():
    client = KalshiClient()
    print("Checking Category of known Crypto events...")
    
    # Event ticker found: KXBTCY-27JAN0100
    try:
        # Fetch individual markets for this event to see their category
        markets = await client.get_event_markets("KXBTCY-27JAN0100")
        if markets:
            print(f"Ticker: {markets[0].ticker} | Category: {markets[0].category}")
        else:
            print("No markets found for KXBTCY-27JAN0100")
    except Exception as e:
        print(f"Error: {e}")

if __name__ == "__main__":
    asyncio.run(main())
