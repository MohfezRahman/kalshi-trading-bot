#!/bin/bash
# kill_bot.sh - Emergency reset for KalshiBot

echo "🛑 Terminating all bot instances..."
pkill -9 -f bot.py 2>/dev/null

echo "🔓 Clearing lock file..."
rm "$(dirname "$0")/bot.lock" 2>/dev/null

echo "🟢 System Reset Complete. You can now start the bot."
