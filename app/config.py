"""
Configuration Management
Handles all environment variables and application settings
"""
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Optional


class Settings(BaseSettings):
    """Application settings from environment variables"""

    model_config = SettingsConfigDict(
        env_file=".env", case_sensitive=True, extra="ignore"
    )

    # WhatsApp API Configuration (required at startup, see validate_whatsapp_configuration)
    WHATSAPP_API_TOKEN: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_BUSINESS_ACCOUNT_ID: str = ""
    WHATSAPP_APP_ID: str = ""
    WHATSAPP_APP_SECRET: Optional[str] = None
    WEBHOOK_VERIFY_TOKEN: str = ""
    WHATSAPP_API_VERSION: str = "v26.0"
    WHATSAPP_API_BASE_URL: str = "https://graph.facebook.com"

    # MongoDB Configuration
    MONGODB_URL: str = "mongodb://localhost:27017"
    MONGODB_DB_NAME: str = "whatsapp_bot"
    MONGO_ROOT_USERNAME: str = ""
    MONGO_ROOT_PASSWORD: str = ""

    # Application Configuration
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    ENVIRONMENT: str = "development"
    LOG_LEVEL: str = "INFO"

    # Transport
    WHATSAPP_API_TIMEOUT_SECONDS: float = 15.0
    WHATSAPP_API_MAX_RETRIES: int = 1

    # Webhook and admin security
    ALLOW_UNSIGNED_WEBHOOKS: bool = False
    ADMIN_API_KEY: str = ""
    ADMIN_ALLOWED_ORIGINS: str = ""  # comma separated, empty means no CORS

    # Outbound (template) messaging
    OUTBOUND_ENABLED: bool = False  # kill switch
    TEST_SEND_ALLOWLIST: str = ""  # comma separated E.164 numbers
    DEFAULT_COUNTRY_CODE: str = ""
    DEFAULT_TEMPLATE_LANGUAGE: str = "en_US"
    OPT_OUT_KEYWORDS: str = "stop,unsubscribe,cancel,end,quit,optout"
    BLOCK_MARKETING_TO_US_NUMBERS: bool = True

    # Sending limits and scheduling
    SEND_RATE_PER_SECOND: int = 5
    PER_RECIPIENT_MIN_INTERVAL_SECONDS: int = 6
    DAILY_LIMIT_FALLBACK: int = 250
    DAILY_LIMIT_SAFETY_MARGIN: float = 0.8
    SEND_WINDOW_START_HOUR: int = 9
    SEND_WINDOW_END_HOUR: int = 21
    SEND_WINDOW_TIMEZONE: str = "Asia/Kolkata"

    # Campaign worker
    SENDING_LEASE_SECONDS: int = 120
    WORKER_POLL_INTERVAL_SECONDS: int = 2
    UNKNOWN_RECONCILE_MINUTES: int = 60
    ALERT_WEBHOOK_URL: str = ""

    # Webhook event pipeline and retention
    WEBHOOK_EVENT_RETENTION_DAYS: int = 30
    INBOUND_MESSAGE_RETENTION_DAYS: int = 90
    EVENT_LEASE_SECONDS: int = 120
    EVENT_MAX_ATTEMPTS: int = 8
    EVENT_RETRY_INTERVAL_SECONDS: int = 30

    def validate_whatsapp_configuration(self) -> None:
        """Validate required WhatsApp settings at application startup."""
        required_values = {
            "WHATSAPP_API_TOKEN": self.WHATSAPP_API_TOKEN,
            "WHATSAPP_PHONE_NUMBER_ID": self.WHATSAPP_PHONE_NUMBER_ID,
            "WHATSAPP_BUSINESS_ACCOUNT_ID": self.WHATSAPP_BUSINESS_ACCOUNT_ID,
            "WEBHOOK_VERIFY_TOKEN": self.WEBHOOK_VERIFY_TOKEN,
            "WHATSAPP_API_VERSION": self.WHATSAPP_API_VERSION,
            "WHATSAPP_API_BASE_URL": self.WHATSAPP_API_BASE_URL,
        }
        missing = [name for name, value in required_values.items() if not value.strip()]
        if missing:
            raise ValueError(
                "Missing required WhatsApp configuration: " + ", ".join(missing)
            )


# Global settings instance
settings = Settings()


def get_whatsapp_api_url() -> str:
    """Get WhatsApp API base URL"""
    return f"{settings.WHATSAPP_API_BASE_URL}/{settings.WHATSAPP_API_VERSION}/{settings.WHATSAPP_PHONE_NUMBER_ID}"
