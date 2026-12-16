"""
debug_markets.py — Test event-based market discovery.
Run: python3 debug_markets.py
"""
import warnings
warnings.filterwarnings("ignore")
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / ".env", override=True)

from kalshi_api import KalshiClient
import config

client = KalshiClient()

print("Fetching open events...")
events, _ = client.get_events(limit=20, status="open")
print(f"Got {len(events)} events\n")

all_markets = []
for event in events[:10]:
    et = event.get("event_ticker", "")
    title = event.get("title", "")[:50]
    mkts = client.get_event_markets(et)
    all_markets.extend(mkts)
    print(f"  [{et}] {title}")
    for m in mkts[:3]:
        print(f"      {m.ticker[:45]:45s} bid={m.yes_bid:2d} ask={m.yes_ask:2d}")

print(f"\nTotal markets from events: {len(all_markets)}")

SKIP = ("KXMVE",)
standard = [m for m in all_markets if not any(m.ticker.startswith(p) for p in SKIP)]
passed = [m for m in standard
          if m.status in ("open","active")
          and config.MIN_MARKET_PRICE <= m.yes_bid <= config.MAX_MARKET_PRICE
          and config.MIN_MARKET_PRICE <= m.yes_ask <= config.MAX_MARKET_PRICE]

print(f"Standard (non-parlay): {len(standard)}")
print(f"Pass price filter    : {len(passed)}")
if passed:
    print("\nTradeable markets:")
    for m in passed[:10]:
        print(f"  {m.ticker[:45]:45s} bid={m.yes_bid} ask={m.yes_ask}  '{m.title[:45]}'")
