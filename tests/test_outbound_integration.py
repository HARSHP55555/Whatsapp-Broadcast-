"""Cross-feature check: campaign send, status webhooks, reply handover and STOP.

Runs the real worker, the real webhook event pipeline and the real message
handler against the fake Meta server. No live Meta call is made.
"""
import pytest
import pytest_asyncio

from app.config import settings
from app.models.schemas import COL_CAMPAIGN_RECIPIENTS, COL_CONTACTS, COL_MESSAGES
from app.routers import webhook
from app.services import campaigns, events
from app.services.database import Database
from app.services.message_handler import MessageHandler
from app.services.rate_limiter import RateLimiter
from app.services.whatsapp import WhatsAppService
from app.workers import campaign_worker
from app.workers.campaign_worker import CampaignWorker
from tests.test_outbound_send import insert_contact, insert_template

PHONE = "+919876543210"
WA_ID = "919876543210"


@pytest_asyncio.fixture
async def stack(fake_meta, monkeypatch):
    monkeypatch.setattr(settings, "OUTBOUND_ENABLED", True)
    monkeypatch.setattr(settings, "SEND_WINDOW_START_HOUR", 0)
    monkeypatch.setattr(settings, "SEND_WINDOW_END_HOUR", 0)
    monkeypatch.setattr(settings, "SEND_RATE_PER_SECOND", 1000)
    monkeypatch.setattr(settings, "WHATSAPP_API_MAX_RETRIES", 0)
    handler = MessageHandler()
    monkeypatch.setattr(webhook, "message_handler", handler)
    worker = CampaignWorker(whatsapp=WhatsAppService(), limiter=RateLimiter())
    yield worker
    await worker.whatsapp.close()
    await handler.whatsapp.close()


async def deliver(value: dict, key: str) -> None:
    """Push one webhook body through the stored-event pipeline, as the router does."""
    body = {"object": "whatsapp_business_account", "entry": [
        {"changes": [{"field": "messages", "value": value}]}
    ]}
    raw = f"{key}:{value}".encode()
    event_id, needs = await events.persist_event(raw, body)
    assert needs
    assert await events.process_event(event_id) is True


def status_value(wamid, status, timestamp, opaque, **extra):
    return {"statuses": [{
        "id": wamid, "status": status, "timestamp": timestamp,
        "recipient_id": WA_ID, "biz_opaque_callback_data": opaque, **extra,
    }]}


def reply_value(message_id, **message):
    return {
        "contacts": [{"wa_id": WA_ID, "profile": {"name": "Asha"}}],
        "messages": [{"id": message_id, "from": WA_ID, "timestamp": "1700000100",
                      **message}],
    }


def sent_types(fake_meta):
    return [c.json.get("type") for c in fake_meta.calls("messages")
            if c.json.get("status") != "read"]


@pytest.mark.asyncio
async def test_campaign_status_reply_and_stop_work_together(stack, fake_meta):
    await insert_template()
    contact = await insert_contact(phone=PHONE)
    campaign = await campaigns.create_campaign(
        name="Summer", template_name="promo",
        param_map={"body": ["$name", "SUMMER"]},
    )
    await campaigns.enqueue_audience(campaign["_id"])
    await campaigns.start_campaign(campaign["_id"])

    # 1. The worker sends the template and stores the wamid.
    assert await stack.run_once() == campaign_worker.PROCESSED
    row = await Database.collection(COL_CAMPAIGN_RECIPIENTS).find_one({})
    wamid = row["wamid"]
    opaque = f"{campaign['_id']}:{row['_id']}"
    assert row["state"] == "accepted"
    assert fake_meta.calls("messages")[0].json["biz_opaque_callback_data"] == opaque

    # 2. Status webhooks move the outbound message and the recipient forward.
    await deliver(status_value(wamid, "sent", "1700000001", opaque), "sent")
    await deliver(status_value(wamid, "read", "1700000003", opaque), "read")
    await deliver(status_value(wamid, "delivered", "1700000002", opaque), "late")
    row = await Database.collection(COL_CAMPAIGN_RECIPIENTS).find_one({})
    doc = await Database.collection(COL_MESSAGES).find_one({"wamid": wamid})
    assert row["state"] == "read"
    assert doc["status"] == "read"

    # 3. A quick-reply tap on the campaign message opens the welcome and menu.
    before = len(sent_types(fake_meta))
    await deliver(reply_value(
        "wamid.IN1", type="button", button={"payload": "Interested", "text": "Yes"},
        context={"id": wamid},
    ), "reply")
    after = sent_types(fake_meta)
    assert len(after) > before
    assert "interactive" in after[before:]
    contact_doc = await Database.collection(COL_CONTACTS).find_one({"_id": contact["_id"]})
    assert contact_doc["last_inbound_at"] is not None

    # 4. STOP opts the contact out and sends one confirmation.
    before = len(sent_types(fake_meta))
    await deliver(reply_value("wamid.IN2", type="text", text={"body": "STOP"}), "stop")
    assert len(sent_types(fake_meta)) == before + 1
    contact_doc = await Database.collection(COL_CONTACTS).find_one({"_id": contact["_id"]})
    assert contact_doc["opt_in"]["status"] == "opted_out"

    # 5. A second campaign to the same contact sends nothing.
    second = await campaigns.create_campaign(
        name="Autumn", template_name="promo",
        param_map={"body": ["$name", "AUTUMN"]},
    )
    await campaigns.enqueue_audience(second["_id"])
    await campaigns.start_campaign(second["_id"])
    template_sends = len([c for c in fake_meta.calls("messages")
                          if c.json.get("type") == "template"])
    while await stack.run_once() == campaign_worker.PROCESSED:
        pass
    assert len([c for c in fake_meta.calls("messages")
                if c.json.get("type") == "template"]) == template_sends
