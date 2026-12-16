import os
import time
import sqlite3

def clear_screen():
    os.system('cls' if os.name == 'nt' else 'clear')

def format_row(row):
    time_str, ticker, action, side, contracts, price, status = row
    ticker_trunc = (ticker[:15] + '..') if len(ticker) > 17 else ticker
    return f"{time_str:^20} | {ticker_trunc:<17} | {action:^8} | {side:^4} | {contracts:>4} | {price:>3}¢ | {status:<8}"

def render_dashboard(db_path="trades.db"):
    if not os.path.exists(db_path):
        clear_screen()
        print(f"Waiting for {db_path} to be created...")
        return
        
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT COUNT(*), SUM(correct), SUM(pnl_cents)
            FROM outcomes
        ''')
        row = cursor.fetchone()
        
        if row and row[0] is not None and row[0] > 0:
            total_trades = row[0]
            wins = row[1] if row[1] else 0
            win_rate = (wins / total_trades * 100) if total_trades else 0
            total_pnl = row[2] if row[2] else 0
        else:
            total_trades = wins = win_rate = total_pnl = 0

        cursor.execute("SELECT COUNT(*) FROM orders")
        orders_row = cursor.fetchone()
        total_orders = orders_row[0] if orders_row else 0
        pending_orders = total_orders - total_trades
        
        cursor.execute('''
            SELECT datetime(o.created_at, 'localtime'), s.ticker, o.action, o.side, o.count, o.yes_price, o.order_status
            FROM orders o
            JOIN signals s ON o.signal_id = s.id
            ORDER BY o.created_at DESC LIMIT 15
        ''')
        recent_orders = cursor.fetchall()
        
        cursor.execute("SELECT balance_cents FROM daily_stats ORDER BY date DESC LIMIT 1")
        bal_row = cursor.fetchone()
        balance_cents = bal_row[0] if bal_row and bal_row[0] else 0
        
        # Partitions (sync with config)
        import config
        crypto_chest = int(balance_cents * config.CRYPTO_ALLOCATION_PCT)
        trad_chest = int(balance_cents * config.TRADITIONAL_ALLOCATION_PCT)

        clear_screen()
        print("="*80)
        print(" 📈 KALSHI BOT LIVE DASHBOARD")
        print("="*80)
        print(f"  Closed Trades:  {total_trades:<10} |  Net PnL:  ${total_pnl/100:+.2f}")
        print(f"  Win Rate:       {win_rate:.1f}% ({wins} wins)   |  Pending:  {pending_orders}")
        print("-" * 80)
        print(f"  💰 Crypto Chest : ${crypto_chest/100:>8.2f} (80%)")
        print(f"  🏛️ Event Chest  : ${trad_chest/100:>8.2f} (20%)")
        print("="*80)
        print(" RECENT ORDERS")
        print("="*80)
        if len(recent_orders) > 0:
            print(f"{'Time':^20} | {'Ticker':<17} | {'Action':^8} | {'Side':^4} | {'Qty '[-4:]} | {'Px '} | {'Status':<8}")
            print("-" * 80)
            for r in recent_orders:
                print(format_row(r))
        else:
            print("  No recent orders.")
            
        print("\n[Auto-refreshing every 15 seconds. Press Ctrl+C to exit.]")
        
    except Exception as e:
        print(f"\nDashboard rendering error: {e}")
    finally:
        if 'conn' in locals():
            conn.close()

if __name__ == "__main__":
    try:
        while True:
            render_dashboard()
            time.sleep(15)
    except KeyboardInterrupt:
        print("\nDashboard closed.")
