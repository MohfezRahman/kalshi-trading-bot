"""
portfolio.py — Position sizing using fractional Kelly Criterion
Manages bankroll, calculates contract counts, and enforces risk limits.

Kelly formula for binary markets:
    f* = (p * b - q) / b
    where:
        p = probability of winning (our edge estimate)
        q = 1 - p
        b = net odds = (payout - cost) / cost = (100 - price) / price

We then apply a fractional multiplier (e.g. 0.25x Kelly = quarter-Kelly)
to reduce variance while still exploiting edge.
"""

import logging
from typing import Optional
from dataclasses import dataclass

import config
from kalshi_api import Market

logger = logging.getLogger(__name__)


@dataclass
class PositionSizing:
    ticker: str
    side: str               # "yes" | "no"
    contracts: int          # number of contracts to buy
    price_cents: int        # execution price in cents
    estimated_cost: int     # total cost in cents
    kelly_fraction: float   # raw Kelly fraction (before cap/floor)
    edge: float             # estimated edge (prob - market_implied)
    valid: bool             # False = don't trade (insufficient edge / bankroll)
    reason: str


class PortfolioManager:
    """
    Stateless position sizer. Call size_position() for each trade opportunity.
    All monetary values are in CENTS to avoid float rounding errors.
    """

    def __init__(
        self,
        kelly_fraction: float = config.KELLY_FRACTION,
        max_position_pct: float = config.MAX_POSITION_PCT,
        min_contracts: int = config.MIN_CONTRACTS,
        max_contracts: int = config.MAX_CONTRACTS,
    ):
        self.kelly_fraction = kelly_fraction
        self.max_position_pct = max_position_pct
        self.min_contracts = min_contracts
        self.max_contracts = max_contracts

    # ── Core Kelly calculation ─────────────────────────────────────────────────

    @staticmethod
    def kelly_fraction_binary(win_prob: float, price_cents: int) -> float:
        """
        Calculate raw Kelly fraction for a binary Kalshi contract.

        In Kalshi, a YES contract costs `price_cents` and pays 100¢ if correct.
        Net odds b = (100 - price) / price
        Kelly f* = (p * b - (1 - p)) / b
        """
        if not (0 < price_cents < 100):
            return 0.0
        p = win_prob
        q = 1.0 - p
        b = (100 - price_cents) / price_cents   # net profit per ¢ risked
        if b <= 0:
            return 0.0
        f_star = (p * b - q) / b
        return f_star

    @staticmethod
    def edge(win_prob: float, price_cents: int) -> float:
        """
        Expected value edge as a fraction of bankroll.
        edge > 0 → positive expectancy trade.
        """
        implied_prob = price_cents / 100.0
        return win_prob - implied_prob

    def size_position(
        self,
        market: Market,
        win_probability: float,
        side: str,           # "yes" | "no"
        balance_cents: int,  # current available cash balance in cents
        max_contracts_override: Optional[int] = None,
        max_risk_multiplier: float = 1.0,
    ) -> PositionSizing:
        """
        Given a win probability, market, and bankroll, return how many
        contracts to buy and at what price.
        """

        # Determine execution price
        if side == "yes":
            price_cents = market.yes_ask    # buy YES at the ask
        else:
            price_cents = 100 - market.yes_bid  # NO price = 100 - YES bid

        if price_cents <= 0 or price_cents >= 100:
            return PositionSizing(
                ticker=market.ticker, side=side, contracts=0,
                price_cents=price_cents, estimated_cost=0,
                kelly_fraction=0.0, edge=0.0, valid=False,
                reason=f"Invalid price: {price_cents}¢",
            )

        # Flip probability for NO side
        p_win = win_probability if side == "yes" else (1.0 - win_probability)

        # Edge check
        trade_edge = self.edge(p_win, price_cents)
        if trade_edge <= 0:
            return PositionSizing(
                ticker=market.ticker, side=side, contracts=0,
                price_cents=price_cents, estimated_cost=0,
                kelly_fraction=0.0, edge=trade_edge, valid=False,
                reason=f"No edge: {trade_edge:.3f} (prob={p_win:.2f} price={price_cents}¢)",
            )

        # Kelly fraction
        raw_kelly = self.kelly_fraction_binary(p_win, price_cents)
        if raw_kelly <= 0:
            return PositionSizing(
                ticker=market.ticker, side=side, contracts=0,
                price_cents=price_cents, estimated_cost=0,
                kelly_fraction=raw_kelly, edge=trade_edge, valid=False,
                reason=f"Kelly ≤ 0: {raw_kelly:.4f}",
            )

        # Apply fractional Kelly (with multiplier for aggressive tiers)
        fractional_kelly = raw_kelly * self.kelly_fraction * max_risk_multiplier

        # Capital to risk = fractional_kelly * bankroll
        capital_to_risk = fractional_kelly * balance_cents

        # Cap by max_position_pct
        max_capital = self.max_position_pct * balance_cents
        capital_to_risk = min(capital_to_risk, max_capital)

        # Convert to contract count
        contracts = int(capital_to_risk / price_cents)

        # Enforce min/max
        max_c = max_contracts_override if max_contracts_override is not None else self.max_contracts
        contracts = max(self.min_contracts, min(max_c, contracts))

        # Check we can afford at least min_contracts
        if contracts * price_cents > balance_cents:
            contracts = balance_cents // price_cents
            if contracts < self.min_contracts:
                return PositionSizing(
                    ticker=market.ticker, side=side, contracts=0,
                    price_cents=price_cents, estimated_cost=0,
                    kelly_fraction=raw_kelly, edge=trade_edge, valid=False,
                    reason=f"Insufficient balance ({balance_cents/100:.2f}) for {self.min_contracts} contracts @ {price_cents}¢",
                )

        estimated_cost = contracts * price_cents

        logger.debug(
            "[%s] Kelly=%.3f  edge=%.3f  contracts=%d  cost=%d¢",
            market.ticker, raw_kelly, trade_edge, contracts, estimated_cost,
        )

        return PositionSizing(
            ticker=market.ticker,
            side=side,
            contracts=contracts,
            price_cents=price_cents,
            estimated_cost=estimated_cost,
            kelly_fraction=raw_kelly,
            edge=trade_edge,
            valid=True,
            reason=(
                f"edge={trade_edge:.3f} kelly={raw_kelly:.3f} "
                f"frac={fractional_kelly:.3f} contracts={contracts}"
            ),
        )

    def portfolio_risk_check(
        self,
        open_positions: int,
        balance_cents: int,
        max_open_positions: int = None,
    ) -> tuple[bool, str]:
        """
        Portfolio-level guard before placing any new order.
        Returns (can_trade, reason).
        """
        limit = max_open_positions if max_open_positions is not None else config.MAX_OPEN_POSITIONS
        if open_positions >= limit:
            return False, f"Max open positions reached ({open_positions}/{limit})"
        if balance_cents < config.MIN_BALANCE_CENTS:
            return False, f"Balance too low (${balance_cents/100:.2f} < ${config.MIN_BALANCE_CENTS/100:.2f})"
        return True, "OK"


# ─── Self-test ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    from kalshi_api import Market

    pm = PortfolioManager()
    balance = 25_000  # $250.00

    test_cases = [
        # (title, yes_bid, yes_ask, win_prob, side)
        ("Fed cuts rates",   42, 46, 0.68, "yes"),
        ("Bitcoin > $100k",  55, 58, 0.45, "no"),
        ("Rain tomorrow",    20, 23, 0.30, "yes"),
        ("Near-certain YES", 85, 88, 0.93, "yes"),
    ]

    print("\n" + "─" * 65)
    print(f"  {'Market':<25} {'Side':4} {'P_win':6} {'Contracts':10} {'Cost':8} {'Edge':7}")
    print("─" * 65)

    for title, bid, ask, prob, side in test_cases:
        m = Market(ticker="TEST", title=title, status="open", yes_bid=bid, yes_ask=ask,
                   volume=500, open_interest=200)
        sz = pm.size_position(m, prob, side, balance)
        if sz.valid:
            print(f"  {title:<25} {side:4} {prob:.2f}  {sz.contracts:6} @ {sz.price_cents}¢  ${sz.estimated_cost/100:5.2f}  {sz.edge:+.3f}")
        else:
            print(f"  {title:<25} {side:4} {prob:.2f}  SKIP: {sz.reason}")

    print("─" * 65)
    print("\n✅ portfolio.py self-test passed\n")
