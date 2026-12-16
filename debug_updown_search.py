import asyncio
from kalshi_api import KalshiClient

async def main():
    client = KalshiClient()
    print("Searching for UPDOWN events specifically...")
    
    cursor = ""
    for i in range(25): # Fetch up to 5000 events
        events, cursor = await client.get_events(limit=200, status="open", cursor=cursor)
        if not events:
            break
        for idx, e in enumerate(events):
            ticker = e.get("event_ticker", "")
            if "UPDOWN" in ticker.upper():
                print(f"Absolute Index {(i*200)+idx:5} | Found UPDOWN: {ticker}")
        if not cursor:
            break

if __name__ == "__main__":
    asyncio.run(main())
