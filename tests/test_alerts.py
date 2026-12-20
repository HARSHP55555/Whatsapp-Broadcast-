import logging

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.config import settings
from app.services.alerts import send_alert


@pytest.mark.asyncio
async def test_alert_logs_without_webhook(monkeypatch, caplog):
    monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", "")
    with caplog.at_level(logging.INFO, logger="whatsapp_bot"):
        await send_alert("error", "Template paused", "name=promo")
    assert "Template paused" in caplog.text


@pytest.mark.asyncio
async def test_alert_posts_slack_compatible_body(monkeypatch):
    received = []

    async def hook(request):
        received.append(await request.json())
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_post("/hook", hook)
    async with TestServer(app) as server:
        monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", str(server.make_url("/hook")))
        await send_alert("critical", "Circuit open", "code=131048")

    assert received == [{"text": "[critical] Circuit open\ncode=131048"}]


@pytest.mark.asyncio
async def test_alert_never_raises_when_webhook_is_unreachable(monkeypatch):
    monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", "http://127.0.0.1:9/hook")
    await send_alert("error", "Unreachable")


@pytest.mark.asyncio
async def test_alert_never_raises_on_http_error(monkeypatch):
    async def hook(request):
        return web.Response(status=500)

    app = web.Application()
    app.router.add_post("/hook", hook)
    async with TestServer(app) as server:
        monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", str(server.make_url("/hook")))
        await send_alert("error", "Server error")


@pytest.mark.asyncio
async def test_alert_never_raises_on_bad_input(monkeypatch):
    monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", "not a url")
    await send_alert(None, None, None)