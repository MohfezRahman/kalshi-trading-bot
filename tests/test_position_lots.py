"""position_lots.py — FIFO buy/sell realized P&L."""

import pytest

import position_lots


def test_fifo_buy_then_sell_realized(tmp_path, monkeypatch):
    monkeypatch.setattr(position_lots, "LOTS_PATH", tmp_path / "lots.json")
    position_lots.apply_kalshi_fill("KX-T1", "buy", "yes", 10, 40, paper=True)
    r = position_lots.apply_kalshi_fill("KX-T1", "sell", "yes", 10, 50, paper=True)
    assert r is not None
    assert r.contracts == 10
    assert r.pnl_cents == 100  # (50-40)*10
    assert r.cost_basis_cents == 400
    assert position_lots.realized_roi_pct(r.pnl_cents, r.cost_basis_cents) == pytest.approx(25.0)


def test_fifo_partial_sell(tmp_path, monkeypatch):
    monkeypatch.setattr(position_lots, "LOTS_PATH", tmp_path / "lots.json")
    position_lots.apply_kalshi_fill("KX-T2", "buy", "yes", 10, 30, paper=False)
    r = position_lots.apply_kalshi_fill("KX-T2", "sell", "yes", 4, 35, paper=False)
    assert r is not None
    assert r.contracts == 4
    assert r.pnl_cents == 20
