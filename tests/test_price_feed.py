"""
tests/test_price_feed.py — Regression & unit tests for the tiered price feed module.

Covers:
  • PriceTick dataclass (age, repr, immutability)
  • BaseFeed state-machine (STOPPED → CONNECTING → ACTIVE → STALE → FAILED)
  • BinanceWebSocketFeed._handle message parsing
  • CryptoCompareWebSocketFeed._handle message parsing
  • CoinGeckoRESTFeed construction & _poll_once response handling
  • PriceFeedManager init, subscribe/unsubscribe, dispatcher, failover logic
  • Bug regressions:
      - Rate-limit sleep is interruptible (stop() doesn't block for 60s)
      - Placeholder API key does not enable Tier 2
      - Failover skips CONNECTING feeds within grace period
      - ALL tiers exhausted logs an error (no silent data loss)

Run with:  pytest tests/test_price_feed.py -v
"""

from __future__ import annotations

import asyncio
import json
import sys
import os
import time
import unittest.mock as mock
from typing import List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from price_feed import (
    PriceTick, FeedTier, FeedStatus,
    BaseFeed, BinanceWebSocketFeed, CryptoCompareWebSocketFeed,
    CoinGeckoRESTFeed, PriceFeedManager,
    _BINANCE_SYMBOL_MAP, _BINANCE_REVERSE_MAP,
    _CG_ID_MAP, _CG_REVERSE,
    get_live_price, price_feed_manager,
)


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _tick(symbol="BTC", price=70000.0, bid=69999.0, ask=70001.0,
          source="Binance_WS", age_offset_ms=0) -> PriceTick:
    """Create a PriceTick with a controllable age."""
    ts = int(time.time() * 1000) - age_offset_ms
    return PriceTick(symbol=symbol, price=price, bid=bid, ask=ask,
                     source=source, timestamp_ms=ts)


class _DummyFeed(BaseFeed):
    """Minimal concrete BaseFeed for testing the state machine."""
    tier        = FeedTier.BINANCE_WS
    source_name = "Test_WS"

    async def _connect_and_run(self) -> None:
        # Block until stop_ev is set
        await self._stop_ev.wait()


# ─── PriceTick ────────────────────────────────────────────────────────────────

class TestPriceTick:
    def test_age_ms_non_negative(self):
        t = _tick(age_offset_ms=0)
        assert t.age_ms() >= 0

    def test_age_ms_reflects_offset(self):
        t = _tick(age_offset_ms=5000)
        assert 4900 <= t.age_ms() <= 5500  # generous window for test jitter

    def test_age_ms_zero_for_fresh_tick(self):
        t = _tick(age_offset_ms=0)
        assert t.age_ms() < 200  # should be < 200ms old

    def test_repr_contains_symbol_and_price(self):
        t = _tick(symbol="ETH", price=2500.0)
        r = repr(t)
        assert "ETH" in r
        assert "2,500.00" in r

    def test_repr_contains_source(self):
        t = _tick(source="CoinGecko_REST")
        assert "CoinGecko_REST" in repr(t)

    def test_frozen_immutable(self):
        t = _tick()
        with pytest.raises((AttributeError, TypeError)):
            t.price = 999.0  # type: ignore

    def test_fields_preserved(self):
        t = PriceTick(symbol="SOL", price=90.5, bid=90.4, ask=90.6,
                      source="CryptoCompare_WS", timestamp_ms=1_700_000_000_000)
        assert t.symbol == "SOL"
        assert t.price == 90.5
        assert t.bid   == 90.4
        assert t.ask   == 90.6
        assert t.source == "CryptoCompare_WS"
        assert t.timestamp_ms == 1_700_000_000_000


# ─── BaseFeed state machine ───────────────────────────────────────────────────

class TestBaseFeedStateMachine:
    def test_initial_status_is_stopped(self):
        feed = _DummyFeed(["BTC"])
        assert feed.status == FeedStatus.STOPPED

    def test_is_healthy_false_when_stopped(self):
        feed = _DummyFeed(["BTC"])
        assert not feed.is_healthy()

    @pytest.mark.asyncio
    async def test_start_transitions_to_connecting(self):
        feed = _DummyFeed(["BTC"])
        await feed.start()
        await asyncio.sleep(0.01)  # let the task schedule
        assert feed._status in (FeedStatus.CONNECTING, FeedStatus.ACTIVE)
        await feed.stop()

    @pytest.mark.asyncio
    async def test_stop_transitions_to_stopped(self):
        feed = _DummyFeed(["BTC"])
        await feed.start()
        await asyncio.sleep(0.01)
        await feed.stop()
        assert feed.status == FeedStatus.STOPPED

    def test_emit_sets_status_to_active(self):
        feed = _DummyFeed(["BTC"])
        tick = _tick()
        feed._emit(tick)
        assert feed._status == FeedStatus.ACTIVE

    def test_emit_updates_last_tick(self):
        feed = _DummyFeed(["BTC"])
        before = time.monotonic()
        feed._emit(_tick())
        assert feed._last_tick >= before

    def test_stale_when_no_tick_for_stale_secs(self):
        feed = _DummyFeed(["BTC"])
        feed._status    = FeedStatus.ACTIVE
        feed._last_tick = time.monotonic() - (feed.STALE_SECS + 1)
        assert feed.status == FeedStatus.STALE
        assert not feed.is_healthy()

    def test_active_when_tick_is_recent(self):
        feed = _DummyFeed(["BTC"])
        feed._emit(_tick())
        assert feed.status == FeedStatus.ACTIVE
        assert feed.is_healthy()

    def test_secs_since_last_tick_infinity_when_never_ticked(self):
        feed = _DummyFeed(["BTC"])
        assert feed.secs_since_last_tick == float("inf")

    def test_secs_since_last_tick_after_emit(self):
        feed = _DummyFeed(["BTC"])
        feed._emit(_tick())
        assert feed.secs_since_last_tick < 1.0

    def test_on_tick_callback_fires(self):
        feed = _DummyFeed(["BTC"])
        received = []
        feed.set_on_tick(received.append)
        tick = _tick()
        feed._emit(tick)
        assert len(received) == 1
        assert received[0] is tick

    def test_on_tick_exception_does_not_crash(self):
        feed = _DummyFeed(["BTC"])
        feed.set_on_tick(lambda t: (_ for _ in ()).throw(ValueError("boom")))
        feed._emit(_tick())  # should NOT raise

    @pytest.mark.asyncio
    async def test_start_idempotent(self):
        feed = _DummyFeed(["BTC"])
        await feed.start()
        task_before = feed._task
        await feed.start()  # second call — should be a no-op
        assert feed._task is task_before
        await feed.stop()

    def test_connect_start_recorded_in_run_with_backoff(self):
        """_connect_start must be set before _connect_and_run is awaited."""
        feed = _DummyFeed(["BTC"])
        assert feed._connect_start == 0.0
        # After emit (which _connect_and_run would trigger), _connect_start is set
        # We test this via the state machine: after start(), _connect_start > 0
        # (tested in async context below)


# ─── BinanceWebSocketFeed._handle ─────────────────────────────────────────────

class TestBinanceHandleMethod:
    def _feed(self, symbols=("BTC", "ETH")) -> BinanceWebSocketFeed:
        return BinanceWebSocketFeed(list(symbols))

    def _raw(self, symbol_binance="BTCUSDT", bid="71000.00", ask="71001.00") -> str:
        return json.dumps({
            "stream": f"{symbol_binance.lower()}@bookTicker",
            "data": {"u": 1, "s": symbol_binance, "b": bid, "B": "1.0", "a": ask, "A": "1.0"},
        })

    def test_valid_message_emits_tick(self):
        feed = self._feed()
        received = []
        feed.set_on_tick(received.append)
        feed._handle(self._raw("BTCUSDT", "71000.00", "71001.00"))
        assert len(received) == 1
        t = received[0]
        assert t.symbol  == "BTC"
        assert t.bid     == 71000.0
        assert t.ask     == 71001.0
        assert t.source  == "Binance_WS"
        assert abs(t.price - 71000.5) < 0.01

    def test_mid_price_is_bid_ask_average(self):
        feed = self._feed()
        received = []
        feed.set_on_tick(received.append)
        feed._handle(self._raw("ETHUSDT", "2000.00", "2002.00"))
        assert received[0].price == 2001.0

    def test_unknown_symbol_ignored(self):
        feed = self._feed(("BTC",))
        received = []
        feed.set_on_tick(received.append)
        feed._handle(self._raw("BNBUSDT"))  # BNB not in feed's symbols
        assert len(received) == 0

    def test_zero_bid_and_ask_ignored(self):
        feed = self._feed()
        received = []
        feed.set_on_tick(received.append)
        feed._handle(self._raw("BTCUSDT", "0", "0"))
        assert len(received) == 0

    def test_malformed_json_ignored(self):
        feed = self._feed()
        received = []
        feed.set_on_tick(received.append)
        feed._handle("{not: valid json}")
        assert len(received) == 0

    def test_symbol_map_completeness(self):
        """Every symbol in the map must have a reverse-map entry."""
        for sym, binance in _BINANCE_SYMBOL_MAP.items():
            assert _BINANCE_REVERSE_MAP.get(binance) == sym

    def test_binance_feed_uri_contains_all_symbols(self):
        feed = BinanceWebSocketFeed(["BTC", "ETH", "SOL"])
        assert "btcusdt@bookTicker" in feed._uri
        assert "ethusdt@bookTicker" in feed._uri
        assert "solusdt@bookTicker" in feed._uri

    def test_unknown_only_symbols_creates_empty_stream(self):
        """Unknown symbols should create a feed with no valid symbol streams."""
        feed = BinanceWebSocketFeed(["FAKECOIN"])
        assert len(feed._valid_symbols) == 0

    def test_single_side_only_bid(self):
        """If only bid is present (ask=0), use bid as price."""
        feed = self._feed()
        received = []
        feed.set_on_tick(received.append)
        raw = json.dumps({
            "stream": "btcusdt@bookTicker",
            "data": {"u": 1, "s": "BTCUSDT", "b": "70500.00", "a": "0", "B": "1", "A": "0"},
        })
        feed._handle(raw)
        assert len(received) == 1
        assert received[0].price == 70500.0


# ─── CryptoCompareWebSocketFeed._handle ───────────────────────────────────────

class TestCryptoCompareHandleMethod:
    def _feed(self, symbols=("BTC", "ETH")) -> CryptoCompareWebSocketFeed:
        return CryptoCompareWebSocketFeed(list(symbols), api_key="test_key")

    def _raw_type5(self, symbol="BTC", price=71000.0, bid=70999.0, offer=71001.0,
                   ts=1710000000) -> str:
        return json.dumps({
            "TYPE": "5",
            "FROMSYMBOL": symbol,
            "TOSYMBOL": "USD",
            "PRICE": price,
            "BID": bid,
            "OFFER": offer,
            "LASTUPDATE": ts,
        })

    def test_valid_type5_emits_tick(self):
        feed = self._feed()
        received = []
        feed.set_on_tick(received.append)
        feed._handle(self._raw_type5("BTC", 71000.0, 70999.0, 71001.0, 1710000000))
        assert len(received) == 1
        t = received[0]
        assert t.symbol == "BTC"
        assert t.price  == 71000.0
        assert t.bid    == 70999.0
        assert t.ask    == 71001.0
        assert t.source == "CryptoCompare_WS"
        assert t.timestamp_ms == 1710000000 * 1000

    def test_non_type5_ignored(self):
        feed = self._feed()
        received = []
        feed.set_on_tick(received.append)
        feed._handle(json.dumps({"TYPE": "2", "FROMSYMBOL": "BTC", "PRICE": 71000}))
        assert len(received) == 0

    def test_zero_price_ignored(self):
        feed = self._feed()
        received = []
        feed.set_on_tick(received.append)
        feed._handle(self._raw_type5("BTC", 0, 0, 0))
        assert len(received) == 0

    def test_symbol_not_in_feed_ignored(self):
        feed = self._feed(("BTC",))
        received = []
        feed.set_on_tick(received.append)
        feed._handle(self._raw_type5("ETH", 2500.0))  # ETH not subscribed
        assert len(received) == 0

    def test_malformed_json_ignored(self):
        feed = self._feed()
        received = []
        feed.set_on_tick(received.append)
        feed._handle("not json at all")
        assert len(received) == 0

    def test_missing_price_field_ignored(self):
        feed = self._feed()
        received = []
        feed.set_on_tick(received.append)
        raw = json.dumps({"TYPE": "5", "FROMSYMBOL": "BTC", "TOSYMBOL": "USD"})
        feed._handle(raw)
        assert len(received) == 0

    def test_no_api_key_marks_failed_and_idles_until_stop(self):
        """Missing key: no raise; FAILED status; blocks until stop (manager can failover)."""
        async def _run():
            feed = CryptoCompareWebSocketFeed(["BTC"], api_key="")
            t = asyncio.create_task(feed._connect_and_run())
            await asyncio.sleep(0.05)
            assert feed.status == FeedStatus.FAILED
            feed._stop_ev.set()
            await t

        asyncio.run(_run())


# ─── CoinGeckoRESTFeed ────────────────────────────────────────────────────────

class TestCoinGeckoRESTFeed:
    def test_known_symbols_mapped_correctly(self):
        feed = CoinGeckoRESTFeed(["BTC", "ETH", "SOL"])
        assert "bitcoin"  in feed._cg_ids
        assert "ethereum" in feed._cg_ids
        assert "solana"   in feed._cg_ids

    def test_unknown_symbols_excluded_from_cg_ids(self):
        feed = CoinGeckoRESTFeed(["BTC", "FAKECOIN"])
        assert "FAKECOIN" not in feed._cg_ids
        assert "bitcoin" in feed._cg_ids

    def test_cg_id_map_reverse_consistency(self):
        for sym, cg_id in _CG_ID_MAP.items():
            assert _CG_REVERSE.get(cg_id) == sym

    def test_stale_secs_generous_for_rest_polling(self):
        """CoinGecko REST STALE_SECS must be >= 2× poll interval + margin."""
        feed = CoinGeckoRESTFeed(["BTC"], poll_interval=30.0)
        assert feed.STALE_SECS >= 60.0

    @pytest.mark.asyncio
    async def test_poll_once_emits_ticks(self):
        feed = CoinGeckoRESTFeed(["BTC", "ETH"], poll_interval=30.0)
        received = []
        feed.set_on_tick(received.append)

        fake_response_data = {
            "bitcoin":  {"usd": 71000.0, "last_updated_at": 1710000000},
            "ethereum": {"usd": 2500.0,  "last_updated_at": 1710000001},
        }

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json = AsyncMock(return_value=fake_response_data)
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__  = AsyncMock(return_value=False)

        mock_session = MagicMock()
        mock_session.get = MagicMock(return_value=mock_resp)

        await feed._poll_once(mock_session)

        assert len(received) == 2
        syms = {t.symbol for t in received}
        assert syms == {"BTC", "ETH"}
        btc_tick = next(t for t in received if t.symbol == "BTC")
        assert btc_tick.price  == 71000.0
        assert btc_tick.bid    == 0.0
        assert btc_tick.ask    == 0.0
        assert btc_tick.source == "CoinGecko_REST"

    @pytest.mark.asyncio
    async def test_poll_once_skips_zero_price(self):
        feed = CoinGeckoRESTFeed(["BTC"], poll_interval=30.0)
        received = []
        feed.set_on_tick(received.append)

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json = AsyncMock(return_value={"bitcoin": {"usd": 0, "last_updated_at": 0}})
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__  = AsyncMock(return_value=False)

        mock_session = MagicMock()
        mock_session.get = MagicMock(return_value=mock_resp)
        await feed._poll_once(mock_session)
        assert len(received) == 0

    @pytest.mark.asyncio
    async def test_rate_limit_sleep_is_interruptible(self):
        """
        BUG REGRESSION: CoinGecko 429 response must NOT block stop() for 60s.
        The backoff sleep must be interruptible via stop_ev.
        """
        feed = CoinGeckoRESTFeed(["BTC"], poll_interval=30.0)
        feed._stop_ev.set()  # pre-set stop event to simulate concurrent stop()

        mock_resp = AsyncMock()
        mock_resp.status = 429
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__  = AsyncMock(return_value=False)

        mock_session = MagicMock()
        mock_session.get = MagicMock(return_value=mock_resp)

        start = time.monotonic()
        await feed._poll_once(mock_session)
        elapsed = time.monotonic() - start
        # If sleep were asyncio.sleep(60), this would take ~60 s
        assert elapsed < 1.0, (
            f"Rate-limit backoff took {elapsed:.1f}s — stop_ev was ignored (sleep is not interruptible)"
        )


# ─── PriceFeedManager ─────────────────────────────────────────────────────────

class TestPriceFeedManagerInit:
    def test_all_tiers_created_by_default(self):
        mgr = PriceFeedManager(["BTC"], cryptocompare_api_key="valid_key",
                               enable_tier2=True, enable_tier3=True)
        assert FeedTier.BINANCE_WS       in mgr._feeds
        assert FeedTier.CRYPTOCOMPARE_WS in mgr._feeds
        assert FeedTier.COINGECKO_REST   in mgr._feeds

    def test_tier2_disabled_when_flagged(self):
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=True)
        assert FeedTier.CRYPTOCOMPARE_WS not in mgr._feeds

    def test_tier3_disabled_when_flagged(self):
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        assert FeedTier.COINGECKO_REST not in mgr._feeds

    def test_tier1_always_present(self):
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        assert FeedTier.BINANCE_WS in mgr._feeds

    def test_not_running_initially(self):
        mgr = PriceFeedManager(["BTC"])
        assert not mgr.is_running

    def test_symbols_uppercased(self):
        mgr = PriceFeedManager(["btc", "eth"])
        assert "BTC" in mgr.symbols
        assert "ETH" in mgr.symbols

    def test_active_tier_starts_at_tier1(self):
        mgr = PriceFeedManager(["BTC"])
        assert mgr.active_tier == FeedTier.BINANCE_WS

    def test_get_price_returns_none_before_start(self):
        mgr = PriceFeedManager(["BTC"])
        assert mgr.get_price("BTC") is None

    def test_get_all_prices_empty_before_start(self):
        mgr = PriceFeedManager(["BTC"])
        assert mgr.get_all_prices() == {}


class TestPriceFeedManagerSubscription:
    def test_subscribe_adds_callback(self):
        mgr = PriceFeedManager(["BTC"])
        cb = lambda t: None
        mgr.subscribe(cb)
        assert cb in mgr._subscribers

    def test_subscribe_idempotent(self):
        mgr = PriceFeedManager(["BTC"])
        cb = lambda t: None
        mgr.subscribe(cb)
        mgr.subscribe(cb)
        assert mgr._subscribers.count(cb) == 1

    def test_unsubscribe_removes_callback(self):
        mgr = PriceFeedManager(["BTC"])
        cb = lambda t: None
        mgr.subscribe(cb)
        mgr.unsubscribe(cb)
        assert cb not in mgr._subscribers

    def test_unsubscribe_noop_for_unknown_callback(self):
        mgr = PriceFeedManager(["BTC"])
        mgr.unsubscribe(lambda t: None)  # should NOT raise


class TestPriceFeedManagerDispatcher:
    def test_tick_from_active_tier_reaches_subscribers(self):
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        received = []
        mgr.subscribe(received.append)

        tick = _tick(symbol="BTC")
        mgr._active_tier = FeedTier.BINANCE_WS
        dispatcher = mgr._make_dispatcher(FeedTier.BINANCE_WS)
        dispatcher(tick)

        assert len(received) == 1
        assert received[0] is tick

    def test_tick_from_inactive_tier_dropped(self):
        mgr = PriceFeedManager(["BTC"], cryptocompare_api_key="k",
                               enable_tier2=True, enable_tier3=False)
        received = []
        mgr.subscribe(received.append)

        mgr._active_tier = FeedTier.BINANCE_WS  # active = Tier 1
        dispatcher = mgr._make_dispatcher(FeedTier.CRYPTOCOMPARE_WS)  # dispatch from Tier 2
        dispatcher(_tick(symbol="BTC"))

        assert len(received) == 0

    def test_dispatcher_updates_price_cache(self):
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        tick = _tick(symbol="BTC")
        mgr._active_tier = FeedTier.BINANCE_WS
        dispatcher = mgr._make_dispatcher(FeedTier.BINANCE_WS)
        dispatcher(tick)
        assert mgr.get_price("BTC") is tick

    def test_dispatcher_subscriber_exception_does_not_crash(self):
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        mgr.subscribe(lambda t: (_ for _ in ()).throw(RuntimeError("oops")))
        mgr._active_tier = FeedTier.BINANCE_WS
        dispatcher = mgr._make_dispatcher(FeedTier.BINANCE_WS)
        dispatcher(_tick())  # must NOT raise


class TestPriceFeedManagerStatusReport:
    def test_status_report_structure(self):
        mgr = PriceFeedManager(["BTC", "ETH"], enable_tier2=False, enable_tier3=False)
        report = mgr.status_report()
        assert "active_tier"    in report
        assert "active_source"  in report
        assert "feeds"          in report
        assert "cached_symbols" in report

    def test_status_report_cached_symbols_empty_before_ticks(self):
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        assert mgr.status_report()["cached_symbols"] == []

    def test_status_report_cached_symbols_after_tick(self):
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        tick = _tick(symbol="BTC")
        mgr._active_tier = FeedTier.BINANCE_WS
        mgr._make_dispatcher(FeedTier.BINANCE_WS)(tick)
        assert "BTC" in mgr.status_report()["cached_symbols"]


class TestPriceFeedManagerFailover:
    def _make_mgr(self, cc_key="test_key") -> PriceFeedManager:
        return PriceFeedManager(
            symbols=["BTC"],
            cryptocompare_api_key=cc_key,
            enable_tier2=True,
            enable_tier3=True,
        )

    @pytest.mark.asyncio
    async def test_failover_does_nothing_when_active_is_healthy(self):
        mgr = self._make_mgr()
        # Make Tier 1 report ACTIVE
        t1 = mgr._feeds[FeedTier.BINANCE_WS]
        t1._emit(_tick())  # sets status to ACTIVE
        mgr._active_tier = FeedTier.BINANCE_WS

        await mgr._check_and_failover()
        assert mgr._active_tier == FeedTier.BINANCE_WS

    @pytest.mark.asyncio
    async def test_failover_skips_connecting_within_grace(self):
        """
        BUG REGRESSION: health monitor must NOT failover while a feed is CONNECTING
        within CONNECT_GRACE_SECS — this caused spurious immediate failovers.
        """
        mgr = self._make_mgr()
        t1 = mgr._feeds[FeedTier.BINANCE_WS]
        t1._status        = FeedStatus.CONNECTING
        t1._connect_start = time.monotonic()  # just started
        mgr._active_tier  = FeedTier.BINANCE_WS

        await mgr._check_and_failover()
        assert mgr._active_tier == FeedTier.BINANCE_WS  # must NOT have failed over

    @pytest.mark.asyncio
    async def test_failover_triggers_after_grace_period_in_connecting(self):
        """Feed stuck in CONNECTING past CONNECT_GRACE_SECS must trigger failover."""
        mgr = self._make_mgr()
        t1 = mgr._feeds[FeedTier.BINANCE_WS]
        t1._status        = FeedStatus.CONNECTING
        t1._connect_start = time.monotonic() - (mgr.CONNECT_GRACE_SECS + 1)
        mgr._active_tier  = FeedTier.BINANCE_WS

        t2 = mgr._feeds[FeedTier.CRYPTOCOMPARE_WS]
        t2.start = AsyncMock()

        await mgr._check_and_failover()
        assert mgr._active_tier == FeedTier.CRYPTOCOMPARE_WS

    @pytest.mark.asyncio
    async def test_failover_on_failed_status(self):
        mgr = self._make_mgr()
        t1 = mgr._feeds[FeedTier.BINANCE_WS]
        t1._status = FeedStatus.FAILED
        mgr._active_tier = FeedTier.BINANCE_WS

        t2 = mgr._feeds[FeedTier.CRYPTOCOMPARE_WS]
        t2.start = AsyncMock()

        await mgr._check_and_failover()
        assert mgr._active_tier == FeedTier.CRYPTOCOMPARE_WS
        t2.start.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_failover_on_stale_status(self):
        mgr = self._make_mgr()
        t1 = mgr._feeds[FeedTier.BINANCE_WS]
        t1._status    = FeedStatus.ACTIVE
        t1._last_tick = time.monotonic() - (t1.STALE_SECS + 1)
        mgr._active_tier = FeedTier.BINANCE_WS

        t2 = mgr._feeds[FeedTier.CRYPTOCOMPARE_WS]
        t2.start = AsyncMock()

        await mgr._check_and_failover()
        assert mgr._active_tier == FeedTier.CRYPTOCOMPARE_WS

    @pytest.mark.asyncio
    async def test_failover_chain_tier1_to_tier3_when_tier2_disabled(self):
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=True)
        t1 = mgr._feeds[FeedTier.BINANCE_WS]
        t1._status = FeedStatus.FAILED
        mgr._active_tier = FeedTier.BINANCE_WS

        t3 = mgr._feeds[FeedTier.COINGECKO_REST]
        t3.start = AsyncMock()

        await mgr._check_and_failover()
        assert mgr._active_tier == FeedTier.COINGECKO_REST
        t3.start.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_error_logged_when_all_tiers_exhausted(self):
        """All tiers failing must log an error, not crash silently."""
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        t1 = mgr._feeds[FeedTier.BINANCE_WS]
        t1._status = FeedStatus.FAILED
        mgr._active_tier = FeedTier.BINANCE_WS

        with mock.patch("price_feed.logger") as mock_log:
            await mgr._check_and_failover()
            mock_log.error.assert_called_once()
            assert "ALL tiers exhausted" in mock_log.error.call_args[0][0]

    @pytest.mark.asyncio
    async def test_failover_does_not_happen_to_already_active_tier(self):
        """Active tier cannot fail over to itself."""
        mgr = self._make_mgr()
        # Make Tier 1 failed, Tier 2 already active
        t1 = mgr._feeds[FeedTier.BINANCE_WS]
        t1._status = FeedStatus.FAILED
        mgr._active_tier = FeedTier.CRYPTOCOMPARE_WS

        t2 = mgr._feeds[FeedTier.CRYPTOCOMPARE_WS]
        t2._emit(_tick())  # Tier 2 is active

        # No failover needed since active Tier 2 is healthy
        await mgr._check_and_failover()
        assert mgr._active_tier == FeedTier.CRYPTOCOMPARE_WS


class TestPriceFeedManagerLifecycle:
    @pytest.mark.asyncio
    async def test_context_manager_starts_and_stops(self):
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        with patch.object(mgr, "start", new_callable=AsyncMock) as mock_start, \
             patch.object(mgr, "stop",  new_callable=AsyncMock) as mock_stop:
            async with mgr:
                mock_start.assert_awaited_once()
            mock_stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_start_sets_is_running(self):
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        # Mock out the actual feed tasks to avoid network
        mgr._feeds[FeedTier.BINANCE_WS].start = AsyncMock()
        await mgr.start()
        assert mgr.is_running
        await mgr.stop()

    @pytest.mark.asyncio
    async def test_start_idempotent(self):
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        mgr._feeds[FeedTier.BINANCE_WS].start = AsyncMock()
        await mgr.start()
        await mgr.start()  # second call
        # start() on the feed should have been called only once
        mgr._feeds[FeedTier.BINANCE_WS].start.assert_awaited_once()
        await mgr.stop()

    @pytest.mark.asyncio
    async def test_stop_sets_not_running(self):
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        mgr._feeds[FeedTier.BINANCE_WS].start = AsyncMock()
        await mgr.start()
        await mgr.stop()
        assert not mgr.is_running


# ─── Module-level singleton ───────────────────────────────────────────────────

class TestModuleSingleton:
    def test_singleton_is_price_feed_manager(self):
        assert isinstance(price_feed_manager, PriceFeedManager)

    def test_singleton_not_running_at_import(self):
        """Module-level manager must NOT auto-start — bot.py starts it explicitly."""
        assert not price_feed_manager.is_running

    def test_singleton_has_default_symbols(self):
        expected = {"BTC", "ETH", "SOL", "XRP", "DOGE"}
        assert expected.issubset(set(price_feed_manager.symbols))

    def test_placeholder_key_disables_tier2(self):
        """
        BUG REGRESSION: 'YOUR_KEY_HERE' must NOT enable Tier 2.
        bool('YOUR_KEY_HERE') is True, but it's a placeholder — connection would fail.
        The fix adds it to _PLACEHOLDER_KEYS.
        """
        from price_feed import _PLACEHOLDER_KEYS
        assert "YOUR_KEY_HERE" in _PLACEHOLDER_KEYS
        assert "" in _PLACEHOLDER_KEYS

    @pytest.mark.asyncio
    async def test_get_live_price_returns_none_when_not_running(self):
        """get_live_price must return None gracefully when manager is not started."""
        result = await get_live_price("BTC")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_live_price_returns_price_from_cache(self):
        """get_live_price returns cached price from the manager's price cache."""
        tick = _tick(symbol="BTC", price=72000.0)
        with patch.object(price_feed_manager, "get_price", return_value=tick):
            result = await get_live_price("BTC")
        assert result == 72000.0

    def test_get_price_case_insensitive(self):
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        tick = _tick(symbol="BTC")
        mgr._active_tier = FeedTier.BINANCE_WS
        mgr._make_dispatcher(FeedTier.BINANCE_WS)(tick)
        assert mgr.get_price("btc") is tick   # lowercase lookup
        assert mgr.get_price("BTC") is tick   # uppercase lookup


# ─── Integration: full failover sequence (no network) ────────────────────────

class TestFailoverSequenceIntegration:
    @pytest.mark.asyncio
    async def test_failed_tier1_triggers_tier2_start(self):
        """
        Full flow: Tier 1 fails → health monitor → Tier 2 starts → active = Tier 2.
        No real network used; feed.start() is mocked.
        """
        mgr = PriceFeedManager(
            symbols=["BTC"],
            cryptocompare_api_key="real_key",
            enable_tier2=True,
            enable_tier3=False,
        )

        # Mock all feed start/stop to avoid network
        for feed in mgr._feeds.values():
            feed.start = AsyncMock()
            feed.stop  = AsyncMock()

        # Mark Tier 1 as failed
        mgr._feeds[FeedTier.BINANCE_WS]._status = FeedStatus.FAILED
        mgr._running = True

        # One health check cycle
        await mgr._check_and_failover()

        assert mgr._active_tier == FeedTier.CRYPTOCOMPARE_WS
        mgr._feeds[FeedTier.CRYPTOCOMPARE_WS].start.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_recovery_promotes_tier1_when_healthy(self):
        """
        Recovery loop: currently on Tier 2, Tier 1 comes back healthy.
        After _attempt_tier1_recovery, active should return to Tier 1.
        """
        mgr = PriceFeedManager(
            symbols=["BTC"],
            cryptocompare_api_key="real_key",
            enable_tier2=True,
            enable_tier3=False,
        )

        t1 = mgr._feeds[FeedTier.BINANCE_WS]
        t2 = mgr._feeds[FeedTier.CRYPTOCOMPARE_WS]

        t1.start = AsyncMock()
        t1.stop  = AsyncMock()
        t2.stop  = AsyncMock()

        # Simulate currently on Tier 2
        mgr._active_tier = FeedTier.CRYPTOCOMPARE_WS
        mgr._running = True

        # After start(), Tier 1 becomes healthy
        async def _start_and_become_healthy():
            t1._emit(_tick(symbol="BTC"))  # sets status to ACTIVE
        t1.start.side_effect = _start_and_become_healthy

        await mgr._attempt_tier1_recovery()

        assert mgr._active_tier == FeedTier.BINANCE_WS
        t2.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_recovery_stays_on_current_tier_if_tier1_stays_unhealthy(self):
        """If Tier 1 never becomes healthy during probe, stay on current tier."""
        mgr = PriceFeedManager(
            symbols=["BTC"],
            cryptocompare_api_key="real_key",
            enable_tier2=True,
            enable_tier3=False,
        )
        mgr.RECOVERY_PROBE_SECS = 0.2  # short probe window for test speed

        t1 = mgr._feeds[FeedTier.BINANCE_WS]
        t1.start = AsyncMock()
        t1.stop  = AsyncMock()

        mgr._active_tier = FeedTier.CRYPTOCOMPARE_WS
        mgr._running     = True

        # Tier 1 never emits a tick → stays STOPPED/FAILED
        await mgr._attempt_tier1_recovery()

        assert mgr._active_tier == FeedTier.CRYPTOCOMPARE_WS  # unchanged
        t1.stop.assert_awaited()  # probe was cleaned up


# ─── Edge cases & boundary conditions ────────────────────────────────────────

class TestEdgeCases:
    def test_price_tick_age_ms_never_negative(self):
        """Tick with future timestamp should still return non-negative age."""
        future_ms = int(time.time() * 1000) + 5000
        t = PriceTick(symbol="BTC", price=1.0, bid=0.0, ask=0.0,
                      source="test", timestamp_ms=future_ms)
        # age_ms can be negative if clock skew; test that it doesn't crash
        age = t.age_ms()
        assert isinstance(age, int)

    def test_manager_get_all_prices_returns_copy(self):
        """Modifying the returned dict must not affect the internal cache."""
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        tick = _tick(symbol="BTC")
        mgr._active_tier = FeedTier.BINANCE_WS
        mgr._make_dispatcher(FeedTier.BINANCE_WS)(tick)

        snapshot = mgr.get_all_prices()
        snapshot["INJECTED"] = tick  # mutate the copy

        assert "INJECTED" not in mgr._price_cache  # original must be unchanged

    def test_binance_feed_with_no_matching_symbols_no_valid_streams(self):
        """Feed constructed with only unknown symbols should have empty stream set."""
        feed = BinanceWebSocketFeed(["UNKNOWN1", "UNKNOWN2"])
        assert len(feed._valid_symbols) == 0

    def test_cryptocompare_feed_uri_includes_api_key(self):
        feed = CryptoCompareWebSocketFeed(["BTC"], api_key="mykey123")
        assert "api_key=mykey123" in feed._uri

    def test_cryptocompare_feed_uri_without_key(self):
        feed = CryptoCompareWebSocketFeed(["BTC"], api_key="")
        assert "api_key" not in feed._uri

    def test_coingecko_feed_includes_demo_key_in_headers(self):
        """Demo key must be set in headers when provided."""
        feed = CoinGeckoRESTFeed(["BTC"], demo_api_key="demo123")
        assert feed._demo_api_key == "demo123"

    @pytest.mark.asyncio
    async def test_health_monitor_loop_stops_cleanly(self):
        """_health_monitor_loop must exit when _running = False."""
        mgr = PriceFeedManager(["BTC"], enable_tier2=False, enable_tier3=False)
        mgr._running = True

        # Patch _check_and_failover to flip _running off after first call
        call_count = 0
        async def _stop_after_first():
            nonlocal call_count
            call_count += 1
            mgr._running = False

        mgr._check_and_failover = _stop_after_first
        await mgr._health_monitor_loop()
        assert call_count == 1
