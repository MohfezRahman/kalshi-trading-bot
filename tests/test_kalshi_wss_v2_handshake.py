import asyncio

import pytest


class _DummyPrivateKey:
    def __init__(self) -> None:
        self.signed_payloads: list[bytes] = []

    def sign(self, data, _padding, _hash_alg):
        # `data` is the bytes payload we are signing.
        self.signed_payloads.append(data)
        return b"dummy-signature"


@pytest.mark.asyncio
async def test_wss_v2_subprotocol_and_signing_path(monkeypatch):
    """
    Verification Artifact for SKILL.md Section 2:
    - WSS_URL points at Kalshi docs path /trade-api/ws/v2 (prod/demo host from KALSHI_ENV)
    - signed handshake payload uses the URL path (no query params)
    """
    import config
    import kalshi_api as kalshi_api_mod
    from kalshi_api import MarketDataStream

    assert kalshi_api_mod.MarketDataStream.WSS_URL == config.KALSHI_WSS_URL
    assert config.KALSHI_WSS_URL.rstrip("/").endswith("/trade-api/ws/v2")
    assert config.KALSHI_WSS_URL.startswith("wss://")

    captured = {}

    class _DummyCtx:
        async def __aenter__(self):
            # Force the listener to take the hard-fail path.
            raise Exception("HTTP 404")

        async def __aexit__(self, exc_type, exc, tb):
            return False

    def _dummy_connect(*args, **kwargs):
        captured["subprotocols"] = kwargs.get("subprotocols")
        return _DummyCtx()

    dummy_key = _DummyPrivateKey()
    monkeypatch.setattr(kalshi_api_mod.websockets, "connect", _dummy_connect)

    stream = MarketDataStream(api_key_id="dummy-key-id", private_key=dummy_key)
    await asyncio.wait_for(stream._listen(), timeout=2.0)

    assert captured.get("subprotocols") is None
    assert dummy_key.signed_payloads, "Expected _sign_ws to call private_key.sign()"
    payload = dummy_key.signed_payloads[0].decode("utf-8", errors="replace")
    assert "/trade-api/ws/v2" in payload

