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
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "MEESHO_API_KEY",
        "META_ACCESS_TOKEN",
        "META_AD_ACCOUNT_ID",
        "WHATSAPP_API_TOKEN",
        "WHATSAPP_PHONE_NUMBER_ID",
        "WHATSAPP_VERIFY_TOKEN",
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
    assert settings.openai_api_key is None
    assert settings.meesho_api_key is None
    assert settings.whatsapp_api_token is None
    assert settings.razorpay_key_id is None


def test_settings_reads_api_keys_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings should load API keys and DB settings from environment variables."""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./custom.db")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("MEESHO_API_KEY", "test-meesho-key")
    monkeypatch.setenv("WHATSAPP_API_TOKEN", "test-wa-token")
    monkeypatch.setenv("META_AD_ACCOUNT_ID", "act_123456")
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_123")
    monkeypatch.setenv("SHIPROCKET_API_EMAIL", "ops@example.com")

    settings = Settings(_env_file=None)

    assert settings.app_env == "production"
    assert settings.debug is True
    assert settings.database_url == "sqlite:///./custom.db"
    assert settings.openai_api_key == "sk-test-openai"
    assert settings.gemini_api_key == "test-gemini-key"
    assert settings.meesho_api_key == "test-meesho-key"
    assert settings.whatsapp_api_token == "test-wa-token"
    assert settings.meta_ad_account_id == "act_123456"
    assert settings.razorpay_key_id == "rzp_test_123"
    assert settings.shiprocket_api_email == "ops@example.com"


def test_get_settings_is_cached() -> None:
    """get_settings should return a cached Settings instance."""
    get_settings.cache_clear()
    first = get_settings()
    second = get_settings()
    assert first is second
