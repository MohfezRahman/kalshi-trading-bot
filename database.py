"""
database.py — SQLite persistence layer for the Kalshi Trading Bot
Logs every trade signal, executed order, and daily PnL snapshot.
"""

import sqlite3
import logging
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import config

logger = logging.getLogger(__name__)


# ─── Schema ───────────────────────────────────────────────────────────────────

SCHEMA = """
-- Every market scan decision (trade or skip)
CREATE TABLE IF NOT EXISTS signals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
    ticker          TEXT    NOT NULL,
    market_title    TEXT    NOT NULL,
    action          TEXT    NOT NULL,  -- "buy_yes" | "buy_no" | "skip"
    consensus_score REAL    NOT NULL,
    inference_source TEXT  NOT NULL DEFAULT 'GEMINI_CLOUD', -- legacy rows may use older tags
    forecasting     REAL,
    sentiment       REAL,
    risk            REAL,
    arbitrage       REAL,
    secondary       REAL,
    yes_bid         INTEGER,
    yes_ask         INTEGER,
    reasoning       TEXT    -- JSON blob of agent reasoning
);

-- Every order placed (paper or real)
CREATE TABLE IF NOT EXISTS orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
    signal_id       INTEGER REFERENCES signals(id),
    ticker          TEXT    NOT NULL,
    action          TEXT    NOT NULL,  -- "buy" | "sell"
    side            TEXT    NOT NULL,  -- "yes" | "no"
    count           INTEGER NOT NULL,
    yes_price       INTEGER NOT NULL,
    estimated_cost  INTEGER NOT NULL,  -- cents
    paper           INTEGER NOT NULL DEFAULT 1,  -- 1=paper, 0=live
    order_id        TEXT,              -- Kalshi order ID (null for paper)
    order_status    TEXT,              -- "executed" | "paper" | "failed"
    error_msg       TEXT,
    expected_price  INTEGER,           -- mid/limit price (cents) when order was sent
    actual_fill_price INTEGER,         -- fill price from Kalshi (cents); NULL if not yet filled
    exec_delta_ms   REAL,              -- execution delta ms (eval start → order confirm)
    decision_time_s REAL              -- seconds from brain start → order sent (decision gate)
);

-- Trade outcomes (filled in when market settles)
CREATE TABLE IF NOT EXISTS outcomes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
    order_id        INTEGER REFERENCES orders(id),
    ticker          TEXT    NOT NULL,
    result          TEXT    NOT NULL,   -- "yes" | "no"
    side            TEXT    NOT NULL,
    count           INTEGER NOT NULL,
    entry_price     INTEGER NOT NULL,
    pnl_cents       INTEGER NOT NULL,   -- positive = profit
    correct         INTEGER NOT NULL    -- 1 = won, 0 = lost
);

-- Daily performance snapshots
CREATE TABLE IF NOT EXISTS daily_stats (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    date            TEXT    UNIQUE NOT NULL,
    trades          INTEGER NOT NULL DEFAULT 0,
    wins            INTEGER NOT NULL DEFAULT 0,
    losses          INTEGER NOT NULL DEFAULT 0,
    pnl_cents       INTEGER NOT NULL DEFAULT 0,
    balance_cents   INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_signals_ticker ON signals(ticker);
CREATE INDEX IF NOT EXISTS idx_orders_ticker  ON orders(ticker);
CREATE INDEX IF NOT EXISTS idx_orders_created ON orders(created_at);
"""


# ─── Database manager ─────────────────────────────────────────────────────────

class TradeDB:
    def __init__(self, db_path: str = config.DB_PATH):
        self.db_path = db_path
        self._init_db()
        logger.info("TradeDB ready at %s", db_path)

    def _init_db(self):
        with self._conn() as conn:
            conn.executescript(SCHEMA)
        self._migrate_orders_slippage()
        self._migrate_orders_validator()
        self._migrate_signals_inference_source()
        self._migrate_orders_decision_time()

    def _migrate_signals_inference_source(self):
        """Add inference_source to signals if missing (existing DBs)."""
        with self._conn() as conn:
            cur = conn.execute("PRAGMA table_info(signals)")
            cols = {row[1] for row in cur.fetchall()}
            if "inference_source" not in cols:
                conn.execute("ALTER TABLE signals ADD COLUMN inference_source TEXT NOT NULL DEFAULT 'GEMINI_CLOUD'")
                logger.info("Migration: added signals.inference_source")

    def _migrate_orders_decision_time(self):
        """Add decision_time_s to orders if missing (existing DBs)."""
        with self._conn() as conn:
            cur = conn.execute("PRAGMA table_info(orders)")
            cols = {row[1] for row in cur.fetchall()}
            if "decision_time_s" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN decision_time_s REAL")
                logger.info("Migration: added orders.decision_time_s")

    def _migrate_orders_validator(self):
        """Add validator column to orders if missing (for OpenRouter failover tracking)."""
        with self._conn() as conn:
            cur = conn.execute("PRAGMA table_info(orders)")
            cols = {row[1] for row in cur.fetchall()}
            if "validator" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN validator TEXT")
                logger.info("Migration: added orders.validator")

    def _migrate_orders_slippage(self):
        """Add slippage/exec columns to orders if missing (existing DBs)."""
        with self._conn() as conn:
            cur = conn.execute("PRAGMA table_info(orders)")
            cols = {row[1] for row in cur.fetchall()}
            for col, typ in [
                ("expected_price", "INTEGER"),
                ("actual_fill_price", "INTEGER"),
                ("exec_delta_ms", "REAL"),
            ]:
                if col not in cols:
                    conn.execute(f"ALTER TABLE orders ADD COLUMN {col} {typ}")
                    logger.info("Migration: added orders.%s", col)

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")  # Optimized for professional tier throughput
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ── Write ─────────────────────────────────────────────────────────────────

    def log_signal(
        self,
        ticker: str,
        market_title: str,
        action: str,
        consensus_score: float,
        agent_scores: dict[str, float],
        yes_bid: int,
        yes_ask: int,
        reasoning: Optional[dict] = None,
        inference_source: str = "GEMINI_CLOUD",
    ) -> int:
        """Insert a signal record; returns new row ID."""
        with self._conn() as conn:
            cur = conn.execute(
                """INSERT INTO signals
                   (ticker, market_title, action, consensus_score,
                    inference_source,
                    forecasting, sentiment, risk, arbitrage, secondary,
                    yes_bid, yes_ask, reasoning)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ticker, market_title, action, consensus_score,
                    inference_source,
                    agent_scores.get("forecasting"),
                    agent_scores.get("sentiment"),
                    agent_scores.get("risk"),
                    agent_scores.get("arbitrage"),
                    agent_scores.get("secondary"),
                    yes_bid, yes_ask,
                    json.dumps(reasoning) if reasoning else None,
                ),
            )
            return cur.lastrowid

    def log_order(
        self,
        signal_id: int,
        ticker: str,
        action: str,
        side: str,
        count: int,
        yes_price: int,
        estimated_cost: int,
        paper: bool,
        order_id: Optional[str] = None,
        order_status: str = "paper",
        error_msg: Optional[str] = None,
        expected_price: Optional[int] = None,
        actual_fill_price: Optional[int] = None,
        exec_delta_ms: Optional[float] = None,
        validator: Optional[str] = None,
        decision_time_s: Optional[float] = None,
    ) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                """INSERT INTO orders
                   (signal_id, ticker, action, side, count, yes_price,
                    estimated_cost, paper, order_id, order_status, error_msg,
                    expected_price, actual_fill_price, exec_delta_ms, validator,
                    decision_time_s)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    signal_id, ticker, action, side, count, yes_price,
                    estimated_cost, int(paper), order_id, order_status, error_msg,
                    expected_price, actual_fill_price, exec_delta_ms, validator,
                    decision_time_s,
                ),
            )
            return cur.lastrowid

    def get_alpha_saved_cents(self) -> int:
        """Sum of realized pnl from orders where validator = 'openrouter_failover' (Brain failover)."""
        with self._conn() as conn:
            cur = conn.execute(
                """SELECT COALESCE(SUM(ot.pnl_cents), 0) AS total
                   FROM outcomes ot
                   JOIN orders o ON ot.order_id = o.id
                   WHERE o.validator = 'openrouter_failover'"""
            )
            row = cur.fetchone()
            return row["total"] if row else 0

    def log_outcome(
        self,
        order_id: int,
        ticker: str,
        result: str,
        side: str,
        count: int,
        entry_price: int,
        pnl_cents: int,
    ) -> int:
        correct = int(result == side)
        with self._conn() as conn:
            cur = conn.execute(
                """INSERT INTO outcomes
                   (order_id, ticker, result, side, count, entry_price, pnl_cents, correct)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (order_id, ticker, result, side, count, entry_price, pnl_cents, correct),
            )
            self._update_daily_stats(conn, pnl_cents, correct)
            return cur.lastrowid

    def _update_daily_stats(self, conn, pnl_cents: int, correct: int):
        today = datetime.now(timezone.utc).date().isoformat()
        conn.execute(
            """INSERT INTO daily_stats (date, trades, wins, losses, pnl_cents)
               VALUES (?, 1, ?, ?, ?)
               ON CONFLICT(date) DO UPDATE SET
                 trades    = trades + 1,
                 wins      = wins + excluded.wins,
                 losses    = losses + excluded.losses,
                 pnl_cents = pnl_cents + excluded.pnl_cents""",
            (today, correct, 1 - correct, pnl_cents),
        )

    def update_daily_balance(self, balance_cents: int):
        today = datetime.now(timezone.utc).date().isoformat()
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO daily_stats (date, balance_cents)
                   VALUES (?, ?)
                   ON CONFLICT(date) DO UPDATE SET balance_cents = excluded.balance_cents""",
                (today, balance_cents),
            )

    # ── Read ──────────────────────────────────────────────────────────────────

    def get_performance_summary(self, days: int = 7) -> dict:
        with self._conn() as conn:
            row = conn.execute(
                """SELECT
                       COUNT(*)         AS total_trades,
                       SUM(correct)     AS wins,
                       SUM(1-correct)   AS losses,
                       SUM(pnl_cents)   AS total_pnl,
                       AVG(pnl_cents)   AS avg_pnl
                   FROM outcomes
                   WHERE created_at >= datetime('now', ?)""",
                (f"-{days} days",),
            ).fetchone()
            total = row["total_trades"] or 0
            wins  = row["wins"] or 0
            return {
                "days":          days,
                "total_trades":  total,
                "wins":          wins,
                "losses":        row["losses"] or 0,
                "win_rate":      wins / total if total else 0.0,
                "total_pnl":     (row["total_pnl"] or 0) / 100.0,
                "avg_pnl":       (row["avg_pnl"] or 0) / 100.0,
            }

    def get_recent_signals(self, limit: int = 20) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT * FROM signals ORDER BY created_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_recent_orders(self, limit: int = 20) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT * FROM orders ORDER BY created_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_daily_stats(self, days: int = 14) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT * FROM daily_stats ORDER BY date DESC LIMIT ?""",
                (days,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_today_realized_pnl_cents(self) -> int:
        """Sum of realized P&L (outcomes) for the current UTC day. Used for daily loss limit."""
        today = datetime.now(timezone.utc).date().isoformat()
        with self._conn() as conn:
            row = conn.execute(
                """SELECT COALESCE(SUM(pnl_cents), 0) AS total
                   FROM outcomes WHERE date(created_at) = ?""",
                (today,),
            ).fetchone()
            return row["total"] if row else 0

    def get_daily_pnl_risk_summary(self, days: int = 30) -> dict:
        """
        Return per-day PnL and risk metrics plus max drawdown over the window.

        For each day (UTC) we report:
          - pnl_cents / pnl_dollars
          - trades, wins, losses, win_rate
          - balance_cents / balance_dollars (end-of-day snapshot, if recorded)
          - avg_edge: average absolute edge (model_prob − implied_prob) for
            trades that settled that day, where edge can be reconstructed from
            the signal consensus_score and order price.
        """
        with self._conn() as conn:
            daily_rows = conn.execute(
                """SELECT * FROM daily_stats ORDER BY date ASC LIMIT ?""",
                (days,),
            ).fetchall()
            if not daily_rows:
                return {"days": days, "rows": [], "max_drawdown_dollars": 0.0, "max_drawdown_pct": 0.0}

            # Map: date -> avg_edge_over_trades
            edge_rows = conn.execute(
                """
                SELECT
                    date(ot.created_at) AS d,
                    AVG(
                        ABS(
                            s.consensus_score - CASE
                                WHEN o.side = 'yes' THEN o.yes_price / 100.0
                                ELSE 1.0 - (o.yes_price / 100.0)
                            END
                        )
                    ) AS avg_edge
                FROM outcomes ot
                JOIN orders  o ON ot.order_id = o.id
                JOIN signals s ON o.signal_id = s.id
                WHERE ot.created_at >= datetime('now', ?)
                GROUP BY d
                """,
                (f"-{days} days",),
            ).fetchall()
            edge_by_date = {row["d"]: row["avg_edge"] for row in edge_rows if row["avg_edge"] is not None}

            rows: list[dict] = []
            equity_series: list[float] = []
            last_equity: float = 0.0

            for r in daily_rows:
                date_str = r["date"]
                trades = r["trades"] or 0
                wins = r["wins"] or 0
                losses = r["losses"] or 0
                pnl_cents = r["pnl_cents"] or 0
                balance_cents = r["balance_cents"] or 0

                win_rate = (wins / trades) if trades else 0.0
                pnl_dollars = pnl_cents / 100.0
                balance_dollars = balance_cents / 100.0 if balance_cents else 0.0
                avg_edge = edge_by_date.get(date_str)

                # Build equity curve for drawdown calculation.
                if balance_cents:
                    equity = balance_cents / 100.0
                else:
                    equity = last_equity + pnl_dollars
                last_equity = equity
                equity_series.append(equity)

                rows.append(
                    {
                        "date": date_str,
                        "trades": trades,
                        "wins": wins,
                        "losses": losses,
                        "win_rate": win_rate,
                        "pnl_cents": pnl_cents,
                        "pnl_dollars": pnl_dollars,
                        "balance_cents": balance_cents,
                        "balance_dollars": balance_dollars,
                        "avg_edge": avg_edge,
                    }
                )

            # Max drawdown over the equity series.
            peak = equity_series[0]
            max_dd = 0.0
            for eq in equity_series:
                if eq > peak:
                    peak = eq
                dd = peak - eq
                if dd > max_dd:
                    max_dd = dd
            max_dd_pct = (max_dd / peak) * 100.0 if peak > 0 else 0.0

            return {
                "days": days,
                "rows": rows,
                "max_drawdown_dollars": max_dd,
                "max_drawdown_pct": max_dd_pct,
            }

    def get_recent_closed_trades(self, limit: int = 10, paper: bool = False) -> list[dict]:
        """Fetch the outcome/PnL of recent closed trades."""
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT ot.*, o.paper, o.side, o.created_at as open_time, ot.pnl_cents as pnl
                   FROM outcomes ot
                   JOIN orders o ON ot.order_id = o.id
                   WHERE o.paper = ?
                   ORDER BY ot.created_at DESC
                   LIMIT ?""",
                (int(paper), limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_paper_trades(self) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM orders WHERE paper = 1"
            ).fetchone()
            return row["n"]

    def get_slippage_and_exec_stats_last_24h(self) -> dict:
        """Return avg slippage (cents), avg exec_delta_ms, and count for last 24h (filled orders only)."""
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT expected_price, actual_fill_price, exec_delta_ms, side
                   FROM orders
                   WHERE created_at >= datetime('now', '-24 hours')
                     AND paper = 0
                     AND order_status = 'executed'
                     AND actual_fill_price IS NOT NULL
                     AND expected_price IS NOT NULL"""
            ).fetchall()
        if not rows:
            return {"avg_slippage_cents": None, "avg_exec_delta_ms": None, "n_orders": 0}
        slippages = []
        exec_deltas = []
        for r in rows:
            exp, act, delta, side = r["expected_price"], r["actual_fill_price"], r["exec_delta_ms"], r["side"]
            if exp is not None and act is not None:
                slippages.append(abs(act - exp))
            if delta is not None:
                exec_deltas.append(delta)
        avg_slip = (sum(slippages) / len(slippages)) if slippages else None
        avg_exec = (sum(exec_deltas) / len(exec_deltas)) if exec_deltas else None
        return {
            "avg_slippage_cents": round(avg_slip, 2) if avg_slip is not None else None,
            "avg_exec_delta_ms": round(avg_exec, 1) if avg_exec is not None else None,
            "n_orders": len(rows),
        }

    def get_market_close_report_data(self, last_hours: float = 24.0) -> dict:
        """
        Data for the daily Market Close Report (5 PM ET / 21:00 UTC).
        Returns: total_pnl_cents, total_trades, avg_slippage_cents, avg_exec_delta_ms,
                 best_trade_ticker (highest edge from signals), worst_slippage_ticker,
                 realized_pnl_cents (from outcomes for orders placed in window).
        """
        interval = f"-{last_hours} hours"
        with self._conn() as conn:
            orders_24 = conn.execute(
                """SELECT id, ticker, signal_id, expected_price, actual_fill_price, exec_delta_ms,
                          yes_price, order_status, paper
                   FROM orders WHERE created_at >= datetime('now', ?)""",
                (interval,),
            ).fetchall()

            total_trades = len(orders_24)
            order_ids_24 = [r["id"] for r in orders_24]

            # Realized P/L from outcomes for these orders
            if order_ids_24:
                placeholders = ",".join("?" * len(order_ids_24))
                pnl_row = conn.execute(
                    f"""SELECT COALESCE(SUM(pnl_cents), 0) AS total_pnl
                        FROM outcomes WHERE order_id IN ({placeholders})""",
                    order_ids_24,
                ).fetchone()
                realized_pnl_cents = pnl_row["total_pnl"] or 0
            else:
                realized_pnl_cents = 0

            # Avg slippage and exec_delta (filled orders with data)
            slippages = []
            exec_deltas = []
            worst_slip_cents = -1.0
            worst_slippage_ticker = None
            for r in orders_24:
                e, a = r["expected_price"], r["actual_fill_price"]
                if e is not None and a is not None:
                    s = abs(a - e)
                    slippages.append(s)
                    if s > worst_slip_cents:
                        worst_slip_cents = s
                        worst_slippage_ticker = r["ticker"]
                if r["exec_delta_ms"] is not None:
                    exec_deltas.append(r["exec_delta_ms"])

            avg_slippage = (sum(slippages) / len(slippages)) if slippages else None
            avg_exec = (sum(exec_deltas) / len(exec_deltas)) if exec_deltas else None

            # Best trade = order in last 24h with highest consensus_score (edge proxy)
            best_trade_ticker = None
            if order_ids_24:
                placeholders = ",".join("?" * len(order_ids_24))
                best_row = conn.execute(
                    f"""SELECT o.ticker, s.consensus_score
                        FROM orders o
                        JOIN signals s ON o.signal_id = s.id
                        WHERE o.id IN ({placeholders})
                        ORDER BY s.consensus_score DESC LIMIT 1""",
                    order_ids_24,
                ).fetchone()
                if best_row:
                    best_trade_ticker = best_row["ticker"]

        return {
            "total_pnl_cents": realized_pnl_cents,
            "total_trades": total_trades,
            "avg_slippage_cents": round(avg_slippage, 2) if avg_slippage is not None else None,
            "avg_exec_delta_ms": round(avg_exec, 1) if avg_exec is not None else None,
            "best_trade_ticker": best_trade_ticker,
            "worst_slippage_ticker": worst_slippage_ticker,
        }

    def get_counts_last_n_hours(self, hours: float = 1.0) -> dict:
        """Return counts of signals and orders in the last N hours (for hourly Discord summary)."""
        with self._conn() as conn:
            # SQLite: datetime('now') is UTC; subtract hours
            interval = f"-{hours} hours"
            signals = conn.execute(
                """SELECT COUNT(*) AS n FROM signals
                   WHERE created_at >= datetime('now', ?)""",
                (interval,),
            ).fetchone()["n"]
            orders = conn.execute(
                """SELECT COUNT(*) AS n FROM orders
                   WHERE created_at >= datetime('now', ?)""",
                (interval,),
            ).fetchone()["n"]
            orders_paper = conn.execute(
                """SELECT COUNT(*) AS n FROM orders
                   WHERE created_at >= datetime('now', ?) AND paper = 1""",
                (interval,),
            ).fetchone()["n"]
            return {"signals": signals, "orders": orders, "orders_paper": orders_paper}

    def get_daily_pnl_dashboard_sql(self, last_hours: float = 24.0) -> dict:
        """
        Data for Daily P&L Dashboard: last 24h settled trades.
        Returns: total_trades, wins, losses, win_rate_pct, daily_change_cents (today UTC),
                 total_volume_cents, top_performer_ticker, top_performer_avg_pnl_cents.
        """
        interval = f"-{last_hours} hours"
        with self._conn() as conn:
            # Outcomes in last 24h
            row = conn.execute(
                """SELECT
                       COUNT(*) AS total_trades,
                       SUM(ot.correct) AS wins,
                       SUM(1 - ot.correct) AS losses,
                       COALESCE(SUM(ot.pnl_cents), 0) AS total_pnl_cents,
                       COALESCE(SUM(ot.entry_price * ot.count), 0) AS total_volume_cents
                   FROM outcomes ot
                   WHERE ot.created_at >= datetime('now', ?)""",
                (interval,),
            ).fetchone()
            total_trades = row["total_trades"] or 0
            wins = row["wins"] or 0
            losses = row["losses"] or 0
            total_pnl_24h = row["total_pnl_cents"] or 0
            total_volume_cents = row["total_volume_cents"] or 0
            win_rate_pct = (wins / total_trades * 100.0) if total_trades else 0.0

            # Daily change: sum realized_pnl for current UTC day
            today_start = datetime.now(timezone.utc).date().isoformat()
            daily_row = conn.execute(
                """SELECT COALESCE(SUM(pnl_cents), 0) AS daily_pnl
                   FROM outcomes WHERE date(created_at) = ?""",
                (today_start,),
            ).fetchone()
            daily_change_cents = daily_row["daily_pnl"] if daily_row else 0

            # Top performer: ticker with highest average pnl (among those with at least 1 trade in 24h)
            top_row = conn.execute(
                """SELECT ot.ticker,
                       AVG(ot.pnl_cents) AS avg_pnl,
                       COUNT(*) AS n
                   FROM outcomes ot
                   WHERE ot.created_at >= datetime('now', ?)
                   GROUP BY ot.ticker
                   ORDER BY avg_pnl DESC
                   LIMIT 1""",
                (interval,),
            ).fetchone()
            top_performer_ticker = top_row["ticker"] if top_row else None
            top_performer_avg_pnl_cents = (top_row["avg_pnl"] if top_row and top_row["avg_pnl"] is not None else None)

        return {
            "total_trades": total_trades,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round(win_rate_pct, 1),
            "daily_change_cents": daily_change_cents,
            "total_pnl_24h_cents": total_pnl_24h,
            "total_volume_cents": total_volume_cents,
            "top_performer_ticker": top_performer_ticker,
            "top_performer_avg_pnl_cents": top_performer_avg_pnl_cents,
        }

    def print_summary(self):
        """Pretty-print a quick performance summary to stdout."""
        s = self.get_performance_summary(days=7)
        print("\n" + "─" * 45)
        print(f"  📊  Last 7-day Performance")
        print("─" * 45)
        print(f"  Trades    : {s['total_trades']}")
        print(f"  Wins/Loss : {s['wins']} / {s['losses']}")
        win_pct = s['win_rate'] * 100
        print(f"  Win rate  : {win_pct:.1f}%")
        print(f"  Total PnL : ${s['total_pnl']:.2f}")
        print(f"  Avg PnL   : ${s['avg_pnl']:.2f} / trade")
        print("─" * 45 + "\n")


# ─── Quick test ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import tempfile, os
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        tmp_path = tf.name

    db = TradeDB(tmp_path)
    sig_id = db.log_signal(
        ticker="TEST-001",
        market_title="Will it rain tomorrow?",
        action="buy_yes",
        consensus_score=0.72,
        agent_scores={"forecasting": 0.75, "sentiment": 0.68, "risk": 0.80, "arbitrage": 0.70, "secondary": 0.65},
        yes_bid=45, yes_ask=47,
        reasoning={"forecasting": "Fundamentals look strong"},
    )
    ord_id = db.log_order(
        signal_id=sig_id,
        ticker="TEST-001",
        action="buy",
        side="yes",
        count=5,
        yes_price=47,
        estimated_cost=235,
        paper=True,
        order_status="paper",
    )
    db.log_outcome(ord_id, "TEST-001", "yes", "yes", 5, 47, 265)
    db.print_summary()
    os.unlink(tmp_path)
    print("✅ database.py self-test passed")
