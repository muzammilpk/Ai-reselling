"""Application configuration loaded from environment variables."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Centralized settings and API keys for reseller-ai.

    Values are read from process environment variables and optionally from a
    local ``.env`` file (never committed to version control).
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    app_name: str = "reseller-ai"
    app_env: str = "development"
    debug: bool = False
    log_level: str = "INFO"
    default_currency: str = "INR"

    # Database
    database_url: str = "sqlite:///./data/reseller_ai.db"

    # Relevance Scoring (Calendar + Google Trends)
    calendar_json_path: str = "data/indian_calendar.json"
    trends_default_states: str = "IN,IN-KL"
    trends_timeframe: str = "today 3-m"
    trends_min_delay_seconds: float = 2.0

    # Product Scoring Model (Rule-Based + XGBoost)
    scoring_min_training_orders: int = 200
    scoring_model_dir: str = "data/models"

    # Dropshipping Unit Economics, Pricing & Alerts
    dropship_payment_fee_pct: float = 2.0
    dropship_default_shipping_inr: float = 50.0
    dropship_cod_handling_cost_inr: float = 30.0
    dropship_default_ad_cost_inr: float = 60.0
    dropship_reverse_shipping_inr: float = 90.0
    dropship_min_expected_profit_inr: float = 50.0
    dropship_price_alert_threshold_pct: float = 1.0

    # Storefront & Indian E-Commerce Disclosures
    storefront_name: str = "Amina"
    storefront_seller_legal_name: str = "Your Business Name"
    storefront_seller_address: str = "Update STOREFRONT_SELLER_ADDRESS in .env"
    storefront_seller_email: str = "support@example.com"
    storefront_seller_phone: str = "+910000000000"
    storefront_seller_gstin: str | None = None
    storefront_cod_limit_inr: float = 2000.0
    storefront_razorpay_test_mode: bool = True
    meta_pixel_id: str | None = None

    # LLM / AI Providers
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-sonnet-4-20250514"
    gemini_api_key: str | None = None

    # Supplier Integrations
    meesho_api_key: str | None = None

    # Meta / Instagram / Advertising
    meta_access_token: str | None = None
    meta_ad_account_id: str | None = None
    instagram_access_token: str | None = None
    google_ads_developer_token: str | None = None
    ads_dry_run_default: bool = True
    ads_daily_budget_cap_inr: float = 500.0
    ads_default_start_budget_inr: float = 250.0
    ads_min_spend_before_pause_inr: float = 300.0
    ads_max_daily_budget_increase_pct: float = 20.0
    storefront_base_url: str = "http://127.0.0.1:8000"

    # Payments & Logistics (India)
    razorpay_key_id: str | None = None
    razorpay_key_secret: str | None = None
    shiprocket_api_email: str | None = None
    shiprocket_api_password: str | None = None

    # Product Discovery & Telegram Alerts (Safe defaults: dry-run ON, bot disabled)
    telegram_enabled: bool = False
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    discovery_dry_run_default: bool = True
    discovery_daily_alert_cap: int = 10
    discovery_top_candidates_limit: int = 5
    discovery_min_rating: float = 3.6
    discovery_max_return_risk: float = 0.35
    discovery_rising_trend_threshold: float = 65.0
    discovery_default_states: str = "IN,IN-KL"


@lru_cache
def get_settings() -> Settings:
    """Return a cached ``Settings`` instance loaded from the environment."""
    return Settings()
