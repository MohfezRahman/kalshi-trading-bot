"""kalshi_api.get_markets — query param wiring (no network)."""

import types

import pytest


@pytest.mark.asyncio
async def test_get_markets_passes_series_ticker():
    captured: dict = {}

    async def fake_request(self, method, path, params=None, **kw):
        captured["params"] = dict(params or {})
        return {"markets": [], "cursor": ""}

    from kalshi_api import KalshiClient

    c = KalshiClient.__new__(KalshiClient)
    c._request = types.MethodType(fake_request, c)

    await KalshiClient.get_markets(c, limit=10, status="open", series_ticker="KXBTC")
    assert captured["params"].get("series_ticker") == "KXBTC"
    assert "category" not in captured["params"]
