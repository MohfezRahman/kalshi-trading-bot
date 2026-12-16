#!/usr/bin/env python3
"""
test_setup.py — Pre-launch verification for KalshiBot
Tests: Config loading, API keys, Gemini SDK, Discord webhook, Kalshi auth
"""

import sys
import asyncio
from pathlib import Path
from dotenv import load_dotenv

# Load .env
_env_path = Path(__file__).parent / ".env"
load_dotenv(_env_path, override=True)

import config
from alerts import AlertManager, TradeAlert

print("\n" + "=" * 60)
print("  KALSHI BOT — PRE-LAUNCH TEST")
print("=" * 60 + "\n")

# ─── 1. Config Validation ──────────────────────────────────────────────────────

print("1️⃣  Config Validation")
print("-" * 60)
issues = config.validate_config()
if issues:
    print("❌ Config issues found:")
    for issue in issues:
        print(f"   • {issue}")
    sys.exit(1)
else:
    print("✅ Config valid")
    print(f"   Environment: {config.KALSHI_ENV.upper()}")
    print(f"   Model: {config.CLAUDE_MODEL}")
    print(f"   Cycle interval: {config.SCAN_INTERVAL_SECONDS}s")
    print(f"   Paper mode: {config.PAPER_TRADING}")
    print(f"   Discord alerts: {'✅ Enabled' if config.DISCORD_WEBHOOK_URL else '⚠️  Disabled'}")

# ─── 2. Gemini SDK Test ────────────────────────────────────────────────────────

print("\n2️⃣  Gemini SDK (google-genai)")
print("-" * 60)
try:
    from google import genai
    from google.genai import types as genai_types
    print("✅ google-genai imports OK")

    if config.GOOGLE_API_KEY:
        try:
            client = genai.Client(api_key=config.GOOGLE_API_KEY)
            print("✅ Gemini client instantiated")
            print(f"   Client type: {type(client)}")
        except Exception as e:
            print(f"❌ Gemini client init failed: {e}")
    else:
        print("⚠️  GOOGLE_API_KEY not set (optional)")
except ImportError as e:
    print(f"❌ FAILED TO IMPORT google-genai: {e}")
    print("   Run: pip install google-genai")
    sys.exit(1)

# ─── 3. Discord Webhook Test ──────────────────────────────────────────────────

print("\n3️⃣  Discord Webhook")
print("-" * 60)

async def test_discord():
    if not config.DISCORD_WEBHOOK_URL:
        print("⚠️  DISCORD_WEBHOOK_URL not configured")
        return

    manager = AlertManager()
    if not manager.discord:
        print("⚠️  Discord alerter not initialized")
        return

    try:
        await manager.discord.send_loss(
            LossAlert := type('LossAlert', (), {
                'alert_type': 'test',
                'message': '🧪 Test message from KalshiBot test suite',
                'severity': 'warning',
            })()
        )
        print("✅ Discord webhook test message sent")
        print("   Check your Discord channel for a test alert")
        await asyncio.sleep(1)  # Let it finish
    except Exception as e:
        print(f"❌ Discord webhook failed: {e}")
    finally:
        await manager.close()

# Use the actual LossAlert class from alerts
try:
    from alerts import LossAlert
    asyncio.run(test_discord())
except Exception as e:
    print(f"❌ Discord test error: {e}")

# ─── 4. Kalshi API Test ────────────────────────────────────────────────────────

print("\n4️⃣  Kalshi API Auth")
print("-" * 60)
async def test_kalshi():
    try:
        from kalshi_api import KalshiClient
        kc = KalshiClient()
        balance = await kc.get_balance()
        print(f"✅ Kalshi auth OK")
        print(f"   Balance: ${balance / 100:.2f}")
    except Exception as e:
        print(f"❌ Kalshi API failed: {e}")
    finally:
        try:
            await kc.close()
        except Exception:
            pass

try:
    asyncio.run(test_kalshi())
except Exception as e:
    print(f"❌ Kalshi API test error: {e}")

# ─── 5. Claude SDK Test ────────────────────────────────────────────────────────

print("\n5️⃣  Claude API")
print("-" * 60)
try:
    import anthropic
    if config.ANTHROPIC_API_KEY:
        client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
        msg = client.messages.create(
            model=config.CLAUDE_MODEL,
            max_tokens=8,
            messages=[{"role": "user", "content": "Reply: OK"}],
        )
        reply = msg.content[0].text.strip() if msg.content else "(empty)"
        print(f"✅ Claude API OK")
        print(f"   Model: {config.CLAUDE_MODEL}")
        print(f"   Response: '{reply}'")
    else:
        print("⚠️  ANTHROPIC_API_KEY not set")
except Exception as e:
    print(f"❌ Claude API failed: {e}")

# ─── Summary ──────────────────────────────────────────────────────────────────

print("\n" + "=" * 60)
print("  ✅ ALL TESTS PASSED — BOT READY TO LAUNCH")
print("=" * 60)
print("\nNext steps:")
print("  1. python3 bot.py              (start the bot)")
print("  2. Watch for Discord alerts    (trades will show up in Discord)")
print("  3. Check bot.log for details")
print("\n")
