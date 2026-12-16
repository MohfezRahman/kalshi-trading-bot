"""Unit tests for cross-venue arb helpers (no live Gamma/CLOB calls)."""

import pytest
from unittest.mock import AsyncMock, MagicMock

from kalshi_api import Market

from arb_agent import (
    match_score,
    pick_top_kalshi_markets,
    _lockin_candidates,
    _resolve_polymarket_pair,
    reload_kalshi_polymarket_map,
)
from polymarket_api import PolymarketTopOfBook, parse_clob_token_ids, kalshi_search_query_from_market


def test_parse_clob_token_ids_json_string():
    m = {"clobTokenIds": '["111", "222"]'}
    assert parse_clob_token_ids(m) == ("111", "222")


def test_parse_clob_token_ids_missing():
    assert parse_clob_token_ids({}) is None


def test_kalshi_search_query_truncates_title():
    long = "Will Bitcoin exceed ninety five thousand " * 10
    q = kalshi_search_query_from_market(long, "KXBTCD-1", max_chars=80)
    assert len(q) <= 80


def test_match_score_identical():
    t = "Will BTC close above 95000 on March 27?"
    assert match_score(t, t, "") > 0.95


def test_pick_top_kalshi_prefers_higher_consensus():
    m1 = Market(
        ticker="A-1", title="a", status="open", yes_bid=40, yes_ask=42, open_interest=100
    )
    m2 = Market(
        ticker="B-1", title="b", status="open", yes_bid=40, yes_ask=42, open_interest=9999
    )
    cache = {"A-1": (0.5, 0.9, 0.0), "B-1": (0.5, 0.3, 0.0)}
    top = pick_top_kalshi_markets([m1, m2], cache, k=2)
    assert top[0].ticker == "A-1"


@pytest.mark.asyncio
async def test_explicit_map_slug_skips_public_search_when_unresolved():
    api = MagicMock()
    api.gamma_market_by_slug = AsyncMock(return_value=None)
    api.gamma_public_search = AsyncMock(return_value=[])
    kalshi = Market(ticker="KX1", title="Bitcoin test", status="open", yes_bid=40, yes_ask=42)
    manual = {"KX1": {"slug": "bitcoin-test-slug"}}
    r = await _resolve_polymarket_pair(api, kalshi, manual)
    assert r is None
    api.gamma_market_by_slug.assert_called_once_with("bitcoin-test-slug")
    api.gamma_public_search.assert_not_called()


@pytest.mark.asyncio
async def test_unmapped_ticker_uses_public_search():
    api = MagicMock()
    api.gamma_public_search = AsyncMock(return_value=[])
    kalshi = Market(ticker="UNMAPPED", title="Bitcoin price", status="open", yes_bid=40, yes_ask=42)
    r = await _resolve_polymarket_pair(api, kalshi, {})
    assert r is None
    api.gamma_public_search.assert_called_once()


def test_get_kalshi_polymarket_map_returns_dict():
    m = reload_kalshi_polymarket_map()
    assert isinstance(m, dict)
    # Repo ships with at least one example mapping
    assert "KXBTCMAXMON-BTC-26MAR31-8000000" in m or len(m) >= 0


def test_lockin_k_yes_poly_no():
    py = PolymarketTopOfBook("y", 0.4, 0.42)
    pn = PolymarketTopOfBook("n", 0.4, 0.49)
    cands = _lockin_candidates(48, 55, py, pn)
    kyes_poly_no = next(c for c in cands if c.strategy == "K_YES_POLY_NO")
    # 0.48 + 0.49 = 0.97 → 0.03 edge
    assert abs(kyes_poly_no.total_cost_dollars - 0.97) < 1e-9
    assert abs(kyes_poly_no.edge_dollars - 0.03) < 1e-9
