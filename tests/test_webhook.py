import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.routers import webhook


client = TestClient(app)


class RecordingHandler:
    def __init__(self):
        self.messages = []
        self.statuses = []

    async def process_message(self, message, value):
        self.messages.append(message)

    async def process_status(self, status):
        self.statuses.append(status)


def test_webhook_verification_success(monkeypatch):
    monkeypatch.setattr(settings, "WEBHOOK_VERIFY_TOKEN", "test-token")
    response = client.get(
        "/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "test-token",
            "hub.challenge": "challenge-value",
        },
    )
    assert response.status_code == 200
    assert response.text == "challenge-value"


def test_webhook_verification_failure(monkeypatch):
    monkeypatch.setattr(settings, "WEBHOOK_VERIFY_TOKEN", "test-token")
    response = client.get(
        "/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong-token",
            "hub.challenge": "challenge-value",
        },
    )
    assert response.status_code == 403


def test_webhook_verification_missing_parameters():
    response = client.get("/webhook")
    assert response.status_code == 400


def test_valid_message_webhook(monkeypatch):
    handler = RecordingHandler()
    monkeypatch.setattr(webhook, "message_handler", handler)
    body = {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"value": {"messages": [{"id": "wamid-1", "type": "text"}]}}]}],
    }
    response = client.post("/webhook", json=body)
    assert response.status_code == 200
    assert handler.messages[0]["id"] == "wamid-1"


def test_duplicate_message_webhook(monkeypatch):
    handler = RecordingHandler()
    seen = set()

    async def process_message(message, value):
        if message["id"] not in seen:
            seen.add(message["id"])
            handler.messages.append(message)

    handler.process_message = process_message
    monkeypatch.setattr(webhook, "message_handler", handler)
    body = {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"value": {"messages": [{"id": "wamid-2", "type": "text"}]}}]}],
    }
    assert client.post("/webhook", json=body).status_code == 200
    assert client.post("/webhook", json=body).status_code == 200
    assert len(handler.messages) == 1


def test_status_webhook_is_separate(monkeypatch):
    handler = RecordingHandler()
    monkeypatch.setattr(webhook, "message_handler", handler)
    body = {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"value": {"statuses": [{"id": "wamid-3", "status": "delivered"}]}}]}],
    }
    response = client.post("/webhook", json=body)
    assert response.status_code == 200
    assert handler.statuses[0]["status"] == "delivered"
    assert handler.messages == []


def test_invalid_signature_rejected(monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", "app-secret")
    response = client.post(
        "/webhook",
        content=b'{"object":"whatsapp_business_account"}',
        headers={"X-Hub-Signature-256": "sha256=" + ("0" * 64)},
    )
    assert response.status_code == 403


def test_valid_signature_accepted(monkeypatch):
    secret = "app-secret"
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", secret)
    payload = json.dumps({"object": "whatsapp_business_account", "entry": []}).encode()
    digest = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    response = client.post(
        "/webhook",
        content=payload,
        headers={"X-Hub-Signature-256": f"sha256={digest}"},
    )
    assert response.status_code == 200


# --- Event pipeline behavior -------------------------------------------------
import httpx
import pytest

from app.models.schemas import COL_WEBHOOK_EVENTS
from app.services import events
from app.services.database import Database


@pytest.fixture(autouse=True)
def _unsigned_webhooks_for_local_tests(monkeypatch):
    """Existing tests post unsigned bodies; a developer .env must not change that."""
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", None)
    monkeypatch.setattr(settings, "ALLOW_UNSIGNED_WEBHOOKS", True)


def _message_body(message_id="wamid-pipeline"):
    return {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"value": {"messages": [{"id": message_id, "type": "text"}]}}]}],
    }


def _async_client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_unsigned_webhook_rejected_without_flag_or_secret(monkeypatch):
    handler = RecordingHandler()
    monkeypatch.setattr(webhook, "message_handler", handler)
    monkeypatch.setattr(settings, "ALLOW_UNSIGNED_WEBHOOKS", False)
    async with _async_client() as http:
        response = await http.post("/webhook", json=_message_body())
    assert response.status_code == 403
    assert handler.messages == []
    assert await Database.collection(COL_WEBHOOK_EVENTS).count_documents({}) == 0


@pytest.mark.asyncio
async def test_unsigned_webhook_accepted_with_flag_and_stored_as_done(monkeypatch):
    handler = RecordingHandler()
    monkeypatch.setattr(webhook, "message_handler", handler)
    async with _async_client() as http:
        response = await http.post("/webhook", json=_message_body())
    assert response.status_code == 200
    event = await Database.collection(COL_WEBHOOK_EVENTS).find_one({})
    assert event["state"] == "done"
    assert handler.messages[0]["id"] == "wamid-pipeline"


@pytest.mark.asyncio
async def test_flag_does_not_bypass_signature_when_secret_is_set(monkeypatch):
    handler = RecordingHandler()
    monkeypatch.setattr(webhook, "message_handler", handler)
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", "app-secret")
    async with _async_client() as http:
        response = await http.post("/webhook", json=_message_body())
    assert response.status_code == 403
    assert handler.messages == []


@pytest.mark.asyncio
async def test_persist_failure_returns_503_so_meta_redelivers(monkeypatch):
    handler = RecordingHandler()
    monkeypatch.setattr(webhook, "message_handler", handler)

    async def broken_persist(raw_body, payload):
        raise RuntimeError("mongodb://admin:hunter2@db down")

    monkeypatch.setattr(events, "persist_event", broken_persist)
    async with _async_client() as http:
        response = await http.post("/webhook", json=_message_body())
    assert response.status_code == 503
    assert "hunter2" not in response.text
    assert handler.messages == []


@pytest.mark.asyncio
async def test_handler_failure_still_acknowledges_and_keeps_event_for_retry(monkeypatch):
    class FailingHandler(RecordingHandler):
        async def process_message(self, message, value):
            raise RuntimeError("boom")

    monkeypatch.setattr(webhook, "message_handler", FailingHandler())
    async with _async_client() as http:
        response = await http.post("/webhook", json=_message_body())
    assert response.status_code == 200
    event = await Database.collection(COL_WEBHOOK_EVENTS).find_one({})
    assert event["state"] == "failed"
    assert event["last_error"] == "RuntimeError"


@pytest.mark.asyncio
async def test_invalid_json_is_acknowledged_and_not_stored():
    async with _async_client() as http:
        response = await http.post("/webhook", content=b"not json")
    assert response.status_code == 200
    assert await Database.collection(COL_WEBHOOK_EVENTS).count_documents({}) == 0
