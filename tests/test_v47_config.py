"""v4.9 config invariants: version tag, hard spend cap, live confirm flags."""

import importlib

import config


def test_version_master_auto():
    assert "4.9" in config.VERSION
    assert "MASTER" in config.VERSION.upper() or "AUTO" in config.VERSION.upper()


def test_daily_ai_spend_cap_default(monkeypatch):
    monkeypatch.delenv("DAILY_AI_SPEND_CAP_USD", raising=False)
    importlib.reload(config)
    assert config.DAILY_AI_SPEND_CAP_USD == 20.0


def test_live_confirm_flags_exist():
    assert hasattr(config, "REQUIRE_LIVE_CONFIRM")
    assert hasattr(config, "CONFIRM_LIVE_TRADING")


def test_min_balance_cents_default_and_numeric_env(monkeypatch):
    monkeypatch.setenv("MIN_BALANCE_CENTS", "2000")
    importlib.reload(config)
    assert config.MIN_BALANCE_CENTS == 2000
    monkeypatch.setenv("MIN_BALANCE_CENTS", "2500.0")
    importlib.reload(config)
    assert config.MIN_BALANCE_CENTS == 2500
    monkeypatch.delenv("MIN_BALANCE_CENTS", raising=False)
    importlib.reload(config)
    assert config.MIN_BALANCE_CENTS == 1000


def test_allowed_categories_defaults(monkeypatch):
    monkeypatch.delenv("SCAN_CRYPTO_UNDERLYINGS_ONLY", raising=False)
    monkeypatch.delenv("ALLOWED_CATEGORIES", raising=False)
    importlib.reload(config)
    assert config.SCAN_CRYPTO_UNDERLYINGS_ONLY is False
    assert config.ALLOWED_CATEGORIES == list(config.DEFAULT_ALLOWED_CATEGORIES)


def test_allowed_categories_empty_env_means_all(monkeypatch):
    monkeypatch.setenv("ALLOWED_CATEGORIES", "")
    importlib.reload(config)
    try:
        assert config.ALLOWED_CATEGORIES == []
    finally:
        monkeypatch.delenv("ALLOWED_CATEGORIES", raising=False)
        importlib.reload(config)


def test_phase2_constants_exist_and_defaults(monkeypatch):
    monkeypatch.delenv("TIER_ORDER_SIZE_TIER3_MIN_EDGE", raising=False)
    importlib.reload(config)
    assert config.TIER_ORDER_SIZE_TIER3_MIN_EDGE == 0.10
    assert config.CRYPTO_GBM_SIGMA_ANNUAL == 0.85
    assert config.HTTP_TIMEOUT_SECONDS == 120.0
    assert config.HTTP_CONNECT_TIMEOUT_SECONDS == 30.0
    assert config.OPENROUTER_SPEND_DEFAULT_IN_USD_PER_MTOK == 0.10
    assert config.OPENROUTER_SPEND_RATES_USD_PER_MTOK["__default__"] == (
        config.OPENROUTER_SPEND_DEFAULT_IN_USD_PER_MTOK,
        config.OPENROUTER_SPEND_DEFAULT_OUT_USD_PER_MTOK,
    )


def test_malformed_numeric_env_falls_back_to_default(monkeypatch):
    """Invalid .env strings must not crash import; helpers fall back to defaults."""
    monkeypatch.setenv("CONSENSUS_THRESHOLD", "not_a_number")
    monkeypatch.setenv("CLAUDE_MAX_TOKENS", "oops")
    monkeypatch.setenv("MIN_CONTRACTS", "3.5")
    importlib.reload(config)
    assert config.CONSENSUS_THRESHOLD == 0.65
    assert config.CLAUDE_MAX_TOKENS == 512
    assert config.MIN_CONTRACTS == 3
    monkeypatch.delenv("CONSENSUS_THRESHOLD", raising=False)
    monkeypatch.delenv("CLAUDE_MAX_TOKENS", raising=False)
    monkeypatch.delenv("MIN_CONTRACTS", raising=False)
    importlib.reload(config)
