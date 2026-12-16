import asyncio
from kalshi_api import KalshiClient

async def main():
    client = KalshiClient()
    # There isn't a direct categories endpoint in V2, 
    # but we can fetch many markets and see their unique categories.
    markets, _ = await client.get_markets(limit=1000)
    categories = set(m.category for m in markets)
    print(f"Categories found: {categories}")
    
    # Also try searching specifically for crypto keywords in subtitles
    crypto_markets = [m for m in markets if any(kw in (m.subtitle or "").upper() for kw in ["BITCOIN", "ETHEREUM", "SOLANA"])]
    print(f"Crypto markets found by subtitle: {len(crypto_markets)}")
    if crypto_markets:
        print(f"Sample crypto ticker: {crypto_markets[0].ticker} ({crypto_markets[0].category})")

if __name__ == "__main__":
    asyncio.run(main())
