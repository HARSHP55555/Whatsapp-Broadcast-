"""Shared test configuration.

The fake credentials are set before any ``app`` import so that tests do not
depend on a developer's shell or .env file.
"""
import os

os.environ.setdefault("WHATSAPP_API_TOKEN", "test-token")
os.environ.setdefault("WHATSAPP_PHONE_NUMBER_ID", "1234567890")
os.environ.setdefault("WHATSAPP_BUSINESS_ACCOUNT_ID", "9876543210")
os.environ.setdefault("WEBHOOK_VERIFY_TOKEN", "test-verify-token")

import pytest_asyncio
from mongomock_motor import AsyncMongoMockClient

from app.config import settings
from app.services.database import Database
from tests.fake_meta import FakeMeta


@pytest_asyncio.fixture(autouse=True)
async def mongo():
    """Replace the MongoDB client with an in-memory double for every test."""
    client = AsyncMongoMockClient()
    saved = (Database._client, Database._db)
    Database._client = client
    Database._db = client[settings.MONGODB_DB_NAME]
    await Database().ensure_indexes()
    yield Database._db
    Database._client, Database._db = saved


@pytest_asyncio.fixture
async def fake_meta(monkeypatch):
    """A fake Meta Graph API; settings.WHATSAPP_API_BASE_URL points at it."""
    server = FakeMeta(
        phone_number_id=settings.WHATSAPP_PHONE_NUMBER_ID,
        waba_id=settings.WHATSAPP_BUSINESS_ACCOUNT_ID,
        app_id=settings.WHATSAPP_APP_ID or "555000111",
    )
    base_url = await server.start()
    monkeypatch.setattr(settings, "WHATSAPP_API_BASE_URL", base_url)
    yield server
    await server.stop()
