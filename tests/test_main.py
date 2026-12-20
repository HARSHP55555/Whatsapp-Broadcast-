"""Tests for app startup, /health, CORS, logging and deployment files."""
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main
from app.config import settings
from app.services.database import Database
from app.services import events
from app.routers import webhook
from app.utils import logger as logger_module

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _signed_webhooks(monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", "app-secret")
    monkeypatch.setattr(settings, "ALLOW_UNSIGNED_WEBHOOKS", False)


def test_health_ok_when_database_answers(monkeypatch):
    async def ping(self):
        return True

    monkeypatch.setattr(Database, "ping", ping)
    response = TestClient(main.create_app()).get("/health")
    assert response.status_code == 200
    assert response.json()["database"] == "connected"


def test_health_503_with_generic_body_when_database_is_down(monkeypatch):
    async def ping(self):
        return False

    monkeypatch.setattr(Database, "ping", ping)
    response = TestClient(main.create_app()).get("/health")
    assert response.status_code == 503
    assert response.json() == {"status": "unhealthy", "database": "disconnected"}


def test_health_503_does_not_leak_exception_text(monkeypatch):
    async def ping(self):
        raise RuntimeError("mongodb://admin:hunter2@db.internal:27017 refused")

    monkeypatch.setattr(Database, "ping", ping)
    response = TestClient(main.create_app()).get("/health")
    assert response.status_code == 503
    assert "hunter2" not in response.text
    assert "mongodb" not in response.text
    assert "refused" not in response.text


def test_startup_requires_app_secret_unless_unsigned_allowed(monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", None)
    with pytest.raises(RuntimeError, match="WHATSAPP_APP_SECRET"):
        main.validate_startup_settings()

    monkeypatch.setattr(settings, "ALLOW_UNSIGNED_WEBHOOKS", True)
    main.validate_startup_settings()

    monkeypatch.setattr(settings, "ALLOW_UNSIGNED_WEBHOOKS", False)
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", "app-secret")
    main.validate_startup_settings()


def test_startup_requires_whatsapp_configuration(monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", "")
    with pytest.raises(ValueError, match="WHATSAPP_API_TOKEN"):
        main.validate_startup_settings()


def test_startup_fails_without_app_secret(monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", None)
    with pytest.raises(RuntimeError):
        with TestClient(main.create_app()):
            pass


def test_startup_fails_when_database_is_unreachable(monkeypatch):
    async def connect(self):
        raise ConnectionError("no route to mongodb://admin:hunter2@db")

    monkeypatch.setattr(Database, "connect", connect)
    with pytest.raises(RuntimeError, match="Database is unreachable") as excinfo:
        with TestClient(main.create_app()):
            pass
    assert "hunter2" not in str(excinfo.value)


def test_lifespan_starts_and_stops_the_sweeper(monkeypatch):
    state = {"started": False, "cancelled": False, "closed": False}

    async def connect(self):
        return None

    async def close(self):
        state["closed"] = True

    async def sweeper():
        import asyncio
        state["started"] = True
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    async def close_whatsapp():
        return None

    monkeypatch.setattr(Database, "connect", connect)
    monkeypatch.setattr(Database, "close", close)
    monkeypatch.setattr(events, "run_sweeper", sweeper)
    monkeypatch.setattr(webhook.message_handler.whatsapp, "close", close_whatsapp)

    with TestClient(main.create_app()) as client:
        assert client.get("/").status_code == 200
    assert state == {"started": True, "cancelled": True, "closed": True}


def preflight(client, origin):
    return client.options(
        "/webhook",
        headers={"Origin": origin, "Access-Control-Request-Method": "POST"},
    )


def test_cors_is_off_by_default(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_ALLOWED_ORIGINS", "")
    response = preflight(TestClient(main.create_app()), "https://evil.example")
    assert "access-control-allow-origin" not in response.headers


def test_cors_allows_only_configured_origins_without_credentials(monkeypatch):
    monkeypatch.setattr(
        settings, "ADMIN_ALLOWED_ORIGINS", "https://admin.example, https://ops.example"
    )
    client = TestClient(main.create_app())

    allowed = preflight(client, "https://ops.example")
    assert allowed.headers["access-control-allow-origin"] == "https://ops.example"
    assert "access-control-allow-credentials" not in allowed.headers

    denied = preflight(client, "https://evil.example")
    assert "access-control-allow-origin" not in denied.headers


@pytest.mark.parametrize("level,expected", [
    ("debug", logging.DEBUG),
    ("WARNING", logging.WARNING),
    ("not-a-level", logging.INFO),
    ("", logging.INFO),
    ("NOTSET_X", logging.INFO),
])
def test_logger_tolerates_invalid_log_level(monkeypatch, level, expected):
    monkeypatch.setattr(settings, "LOG_LEVEL", level)
    try:
        configured = logger_module.setup_logging()
        assert configured.level == expected
    finally:
        monkeypatch.undo()
        logger_module.setup_logging()


def test_dockerfile_healthcheck_checks_http_status_without_requests():
    dockerfile = (ROOT / "deployment" / "Dockerfile").read_text(encoding="utf-8")
    healthcheck = dockerfile[dockerfile.index("HEALTHCHECK"):]
    assert "urllib.request" in healthcheck
    assert "requests" not in healthcheck.replace("urllib.request", "")
    assert "status" in healthcheck and "sys.exit" in healthcheck


def test_compose_hardening_and_worker_service():
    compose = (ROOT / "deployment" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "27017:27017" not in compose
    assert "MONGO_INITDB_ROOT_USERNAME: ${MONGO_ROOT_USERNAME:?" in compose
    assert "MONGO_INITDB_ROOT_PASSWORD: ${MONGO_ROOT_PASSWORD:?" in compose
    assert "MONGODB_URL: ${MONGODB_URL:?" in compose
    assert "mongodb://mongodb:27017" not in compose
    assert "campaign-worker:" in compose
    assert "app.workers.campaign_worker" in compose
