import asyncio
import json
from kalshi_api import KalshiClient

async def main():
    client = KalshiClient()
    print("Fetching RAW market data for KXBTCY...")
    
    # Use _request directly to see the raw JSON
    data = await client._request("GET", "/markets/KXBTCY-27JAN0100-B97500")
    print(json.dumps(data, indent=2))

if __name__ == "__main__":
    asyncio.run(main())
