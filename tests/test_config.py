"""Tests for application settings and startup validation."""
import pytest

from app.config import Settings

REQUIRED = {
    "WHATSAPP_API_TOKEN": "t",
    "WHATSAPP_PHONE_NUMBER_ID": "1",
    "WHATSAPP_BUSINESS_ACCOUNT_ID": "2",
    "WEBHOOK_VERIFY_TOKEN": "v",
}


def make_settings(**overrides) -> Settings:
    """Build Settings from explicit values, ignoring env and .env files."""
    return Settings(_env_file=None, **{**REQUIRED, **overrides})


def test_settings_construct_without_credentials(monkeypatch):
    for name in REQUIRED:
        monkeypatch.delenv(name, raising=False)
    Settings(_env_file=None)


@pytest.mark.parametrize("name", sorted(REQUIRED))
def test_startup_validation_fails_on_missing_value(name):
    settings = make_settings(**{name: ""})
    with pytest.raises(ValueError, match=name):
        settings.validate_whatsapp_configuration()


def test_startup_validation_passes_with_all_values():
    make_settings().validate_whatsapp_configuration()


def test_kill_switch_defaults_to_false(monkeypatch):
    monkeypatch.delenv("OUTBOUND_ENABLED", raising=False)
    assert make_settings().OUTBOUND_ENABLED is False


def test_secure_and_limit_defaults(monkeypatch):
    for name in ("ALLOW_UNSIGNED_WEBHOOKS", "SEND_RATE_PER_SECOND", "ADMIN_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    s = make_settings()
    assert s.ALLOW_UNSIGNED_WEBHOOKS is False
    assert s.ADMIN_API_KEY == ""
    assert s.ADMIN_ALLOWED_ORIGINS == ""
    assert s.DEFAULT_TEMPLATE_LANGUAGE == "en_US"
    assert s.SEND_RATE_PER_SECOND == 5
    assert s.PER_RECIPIENT_MIN_INTERVAL_SECONDS == 6
    assert s.DAILY_LIMIT_FALLBACK == 250
    assert s.DAILY_LIMIT_SAFETY_MARGIN == 0.8
    assert (s.SEND_WINDOW_START_HOUR, s.SEND_WINDOW_END_HOUR) == (9, 21)
    assert s.SEND_WINDOW_TIMEZONE == "Asia/Kolkata"
    assert s.BLOCK_MARKETING_TO_US_NUMBERS is True
    assert s.SENDING_LEASE_SECONDS == 120
    assert s.EVENT_MAX_ATTEMPTS == 8
    assert s.WEBHOOK_EVENT_RETENTION_DAYS == 30
    assert s.INBOUND_MESSAGE_RETENTION_DAYS == 90


def test_removed_settings_are_gone():
    s = make_settings()
    for name in ("MAX_MESSAGE_LENGTH", "RATE_LIMIT_MESSAGES", "SESSION_TIMEOUT"):
        assert not hasattr(s, name)


def test_env_example_lists_every_setting():
    from pathlib import Path

    text = (Path(__file__).resolve().parent.parent / ".env.example").read_text()
    listed = {
        line.split("=", 1)[0]
        for line in text.splitlines()
        if "=" in line and not line.startswith("#")
    }
    assert set(Settings.model_fields) <= listed
