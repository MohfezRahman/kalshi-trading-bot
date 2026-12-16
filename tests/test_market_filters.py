"""market_filters.py — parlay ticker + multi-leg text heuristics."""

from types import SimpleNamespace

from market_filters import (
    is_strict_crypto_map_builder_market,
    passes_map_builder_single_event_filters,
    text_suggests_multi_leg_parlay,
    ticker_is_parlay_mve,
)


def test_ticker_parlay_prefixes():
    assert ticker_is_parlay_mve("KXMVEOSCARS-S2026-X")
    assert ticker_is_parlay_mve("KXMVECROSSCATEGORY-S2026-A")
    assert ticker_is_parlay_mve("KXMVESPORTSMULTIGAMEEXTENDED-S2026-B")
    assert not ticker_is_parlay_mve("KXBTCD-26MAR31-T80000")


def test_text_multi_leg_comma_yes():
    s = "yes Los Angeles L, yes Portland wins by over 8.5 Points"
    assert text_suggests_multi_leg_parlay(s, "")


def test_text_single_event_ok():
    assert not text_suggests_multi_leg_parlay("Will Bitcoin be above $60,000 on Mar 31?", "")
    assert not text_suggests_multi_leg_parlay("Ethereum above $3,200 this week?", "")


def test_passes_map_builder():
    good = SimpleNamespace(
        ticker="KXBTCD-26MAR31-T80000",
        title="Will Bitcoin be above $80,000 on Mar 31?",
        subtitle="",
    )
    assert passes_map_builder_single_event_filters(good)

    bad_ticker = SimpleNamespace(
        ticker="KXMVESPORTSMULTIGAMEEXTENDED-S2026-A-B",
        title="Some title",
        subtitle="",
    )
    assert not passes_map_builder_single_event_filters(bad_ticker)

    bad_text = SimpleNamespace(
        ticker="KXBTC-OK",
        title="yes Team A, yes Team B both win",
        subtitle="",
    )
    assert not passes_map_builder_single_event_filters(bad_text)


def test_strict_crypto_excludes_nba_mention_mislabeled():
    """Kalshi can tag non-crypto under Crypto; whitelist must reject by ticker/title."""
    nba = SimpleNamespace(
        ticker="KXNBAMENTION-26MAR25-LAL",
        title="Will LeBron be mentioned 5+ times?",
        subtitle="",
    )
    assert not is_strict_crypto_map_builder_market(nba)
    assert not passes_map_builder_single_event_filters(nba)


def test_strict_crypto_includes_btcd_ticker():
    m = SimpleNamespace(
        ticker="KXBTCD-26MAR31-T80000",
        title="Will Bitcoin be above $80,000 on Mar 31?",
        subtitle="",
    )
    assert is_strict_crypto_map_builder_market(m)
    assert passes_map_builder_single_event_filters(m)


def test_strict_crypto_title_allows_explicit_asset_without_series_prefix():
    m = SimpleNamespace(
        ticker="KXFOOBAR-1",
        title="Will Solana close above $200 this week?",
        subtitle="",
    )
    assert is_strict_crypto_map_builder_market(m)
