"""Tests for environment-driven configuration in config.py."""

import pytest

from config import Settings, get_settings


def test_default_settings_without_api_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings should initialize cleanly with defaults when API keys are unset."""
    for env_var in (
        "APP_NAME",
        "APP_ENV",
        "DEBUG",
        "LOG_LEVEL",
        "DEFAULT_CURRENCY",
        "DATABASE_URL",
        "DROPSHIP_PAYMENT_FEE_PCT",
        "DROPSHIP_DEFAULT_SHIPPING_INR",
        "DROPSHIP_COD_HANDLING_COST_INR",
        "DROPSHIP_DEFAULT_AD_COST_INR",
        "DROPSHIP_REVERSE_SHIPPING_INR",
        "DROPSHIP_MIN_EXPECTED_PROFIT_INR",
        "DROPSHIP_PRICE_ALERT_THRESHOLD_PCT",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "MEESHO_API_KEY",
        "META_ACCESS_TOKEN",
        "META_AD_ACCOUNT_ID",
        "INSTAGRAM_ACCESS_TOKEN",
        "GOOGLE_ADS_DEVELOPER_TOKEN",
        "RAZORPAY_KEY_ID",
        "RAZORPAY_KEY_SECRET",
        "SHIPROCKET_API_EMAIL",
        "SHIPROCKET_API_PASSWORD",
    ):
        monkeypatch.delenv(env_var, raising=False)

    settings = Settings(_env_file=None)

    assert settings.app_name == "reseller-ai"
    assert settings.app_env == "development"
    assert settings.debug is False
    assert settings.default_currency == "INR"
    assert settings.database_url == "sqlite:///./data/reseller_ai.db"
    assert settings.dropship_payment_fee_pct == 2.0
    assert settings.dropship_default_shipping_inr == 50.0
    assert settings.dropship_cod_handling_cost_inr == 30.0
    assert settings.dropship_default_ad_cost_inr == 60.0
    assert settings.dropship_reverse_shipping_inr == 90.0
    assert settings.dropship_min_expected_profit_inr == 50.0
    assert settings.dropship_price_alert_threshold_pct == 1.0
    assert settings.openai_api_key is None
    assert settings.meesho_api_key is None
    assert settings.razorpay_key_id is None


def test_settings_reads_api_keys_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings should load API keys and dropshipping settings from env vars."""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./custom.db")
    monkeypatch.setenv("DROPSHIP_PAYMENT_FEE_PCT", "3.0")
    monkeypatch.setenv("DROPSHIP_DEFAULT_AD_COST_INR", "75.0")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("MEESHO_API_KEY", "test-meesho-key")
    monkeypatch.setenv("META_AD_ACCOUNT_ID", "act_123456")
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_123")
    monkeypatch.setenv("SHIPROCKET_API_EMAIL", "ops@example.com")

    settings = Settings(_env_file=None)

    assert settings.app_env == "production"
    assert settings.debug is True
    assert settings.database_url == "sqlite:///./custom.db"
    assert settings.dropship_payment_fee_pct == 3.0
    assert settings.dropship_default_ad_cost_inr == 75.0
    assert settings.openai_api_key == "sk-test-openai"
    assert settings.gemini_api_key == "test-gemini-key"
    assert settings.meesho_api_key == "test-meesho-key"
    assert settings.meta_ad_account_id == "act_123456"
    assert settings.razorpay_key_id == "rzp_test_123"
    assert settings.shiprocket_api_email == "ops@example.com"


def test_get_settings_is_cached() -> None:
    """get_settings should return a cached Settings instance."""
    get_settings.cache_clear()
    first = get_settings()
    second = get_settings()
    assert first is second
