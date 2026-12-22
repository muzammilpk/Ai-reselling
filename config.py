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

    # LLM / AI Providers
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    gemini_api_key: str | None = None

    # Meesho Integration
    meesho_api_key: str | None = None

    # Meta / Instagram / WhatsApp Business
    meta_access_token: str | None = None
    meta_ad_account_id: str | None = None
    whatsapp_api_token: str | None = None
    whatsapp_phone_number_id: str | None = None
    whatsapp_verify_token: str | None = None
    instagram_access_token: str | None = None

    # Advertising
    google_ads_developer_token: str | None = None

    # Payments & Logistics (India)
    razorpay_key_id: str | None = None
    razorpay_key_secret: str | None = None
    shiprocket_api_email: str | None = None
    shiprocket_api_password: str | None = None


@lru_cache
def get_settings() -> Settings:
    """Return a cached ``Settings`` instance loaded from the environment."""
    return Settings()
