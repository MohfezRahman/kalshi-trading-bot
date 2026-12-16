import asyncio
from kalshi_api import KalshiClient

async def main():
    client = KalshiClient()
    print("Searching for Crypto markets on PROD...")
    
    # Try searching for many markets and filtering
    # Increase limit to 1000 (max)
    markets, _ = await client.get_markets(limit=1000, status="open")
    
    mves = [m for m in markets if m.ticker.startswith("KXMVE")]
    others = [m for m in markets if not m.ticker.startswith("KXMVE")]
    
    print(f"Total fetched: {len(markets)}")
    print(f"MVE markets: {len(mves)}")
    print(f"Other markets: {len(others)}")
    
    if others:
        print(f"First 10 non-MVE tickers: {[m.ticker for m in others[:10]]}")
    
    # Try filtering by categories that might contain crypto
    for cat in ["Crypto", "Cryptocurrency", "Finance", "Economics"]:
        try:
            m_cat, _ = await client.get_markets(limit=100, status="open", category=cat)
            print(f"Category '{cat}' count: {len(m_cat)}")
            if m_cat:
                print(f"  Sample: {m_cat[0].ticker}")
        except Exception as e:
            print(f"Category '{cat}' error: {e}")

if __name__ == "__main__":
    asyncio.run(main())
