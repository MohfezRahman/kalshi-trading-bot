import asyncio
import sys
from pathlib import Path

# Fix path to import local modules
sys.path.append(str(Path(__file__).parent))

from alerts import AlertManager, TradeAlert
import config

async def test_dual_modes():
    print("🔔 Initializing Discord Alert Test...")
    manager = AlertManager()
    
    # 🧪 TEST 1: PAPER TRADE (Simulated Blue)
    print("📡 Sending PAPER trade alert (Politics)...")
    await manager.alert_trade(
        TradeAlert(
            ticker="GOV-SHUTDOWN-MARCH",
            side="yes",
            count=25,
            price_cents=12,
            consensus_score=0.88,
            cost_cents=300,
            edge=0.15,
            is_paper=True,    # Trigger SIMULATED BLUE
            category="politics" # Trigger 🏛️ Icon
        )
    )
    
    await asyncio.sleep(1) # Small gap

    # 🚨 TEST 2: LIVE MONEY (Real Money Red)
    print("📡 Sending LIVE money trade alert (Crypto)...")
    await manager.alert_trade(
        TradeAlert(
            ticker="KXBTC-27MAR-75000",
            side="no",
            count=5,
            price_cents=45,
            consensus_score=0.72,
            cost_cents=225,
            edge=0.07,
            is_paper=False,   # Trigger REAL MONEY RED
            category="crypto"   # Trigger ⚡ Icon
        )
    )

    await manager.close()
    print("\n✅ DONE! Please check Discord.")
    print("   1. Check for BLUE embed with 'SIMULATED' title and 🏛️ icon.")
    print("   2. Check for RED embed with 'LIVE EXECUTION' title and ⚡ icon.")

if __name__ == "__main__":
    asyncio.run(test_dual_modes())
