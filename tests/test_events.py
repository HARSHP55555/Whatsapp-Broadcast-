"""Tests for the webhook event pipeline (app/services/events.py)."""
import json
from datetime import timedelta

import pytest

from app.config import settings
from app.models.schemas import COL_WEBHOOK_EVENTS
from app.routers import webhook
from app.services import account_events, events, optout, templates
from app.services.database import Database
from app.utils.clock import as_utc, utcnow


def message_body(*message_ids, field=None):
    change = {"value": {"messages": [{"id": m, "type": "text", "from": "15550001111"} for m in message_ids]}}
    if field:
        change["field"] = field
    return {"object": "whatsapp_business_account", "entry": [{"changes": [change]}]}


def as_raw(body):
    return json.dumps(body, sort_keys=True).encode()


class ClaimingHandler:
    """Stands in for MessageHandler: dedupes per message id with the real claim."""

    def __init__(self):
        self.db = Database()
        self.replies = []
        self.statuses = []
        self.fail_once = set()
        self.always_fail = False

    async def process_message(self, message, value):
        message_id = message["id"]
        if not await self.db.claim_message(message_id):
            return
        try:
            if self.always_fail:
                raise RuntimeError("secret detail 15550001111")
            if message_id in self.fail_once:
                self.fail_once.discard(message_id)
                raise RuntimeError("transient")
            self.replies.append(message_id)
            await self.db.complete_message(message_id)
        except Exception:
            await self.db.release_message(message_id)
            raise

    async def process_status(self, status):
        self.statuses.append(status)


@pytest.fixture
def handler(monkeypatch):
    instance = ClaimingHandler()
    monkeypatch.setattr(webhook, "message_handler", instance)
    return instance


@pytest.fixture
def alerts(monkeypatch):
    sent = []

    async def fake_alert(severity, title, detail=""):
        sent.append((severity, title, detail))

    monkeypatch.setattr(events, "send_alert", fake_alert)
    return sent


async def stored(event_id):
    return await Database.collection(COL_WEBHOOK_EVENTS).find_one({"event_id": event_id})


async def ingest(body):
    return await events.persist_event(as_raw(body), body)


@pytest.mark.asyncio
async def test_same_body_twice_is_processed_once(handler):
    body = message_body("wamid-a")
    event_id, needs_processing = await ingest(body)
    assert needs_processing is True
    assert event_id == events.event_id_for(as_raw(body))
    assert await events.process_event(event_id) is True

    same_id, needs_processing = await ingest(body)
    assert same_id == event_id
    assert needs_processing is False
    assert await events.process_event(event_id) is False
    assert handler.replies == ["wamid-a"]
    assert (await stored(event_id))["state"] == "done"


@pytest.mark.asyncio
async def test_duplicate_while_not_yet_processed_still_runs_once(handler):
    body = message_body("wamid-b")
    event_id, _ = await ingest(body)
    _, needs_processing = await ingest(body)
    assert needs_processing is True  # first task has not run yet
    assert await events.process_event(event_id) is True
    assert await events.process_event(event_id) is False
    assert handler.replies == ["wamid-b"]


@pytest.mark.asyncio
async def test_handler_failure_leaves_event_failed_and_sweeper_completes_it(handler, monkeypatch):
    monkeypatch.setattr(settings, "EVENT_RETRY_INTERVAL_SECONDS", 0)
    handler.fail_once.add("wamid-2")
    event_id, _ = await ingest(message_body("wamid-1", "wamid-2"))

    assert await events.process_event(event_id) is False
    event = await stored(event_id)
    assert event["state"] == "failed"
    assert event["attempts"] == 1
    assert event["last_error"] == "RuntimeError"
    assert handler.replies == ["wamid-1"]

    assert await events.reprocess_pending() == 1
    event = await stored(event_id)
    assert event["state"] == "done"
    assert event["attempts"] == 2
    assert event["last_error"] is None
    # wamid-1 was answered on the first attempt and is not answered again.
    assert handler.replies == ["wamid-1", "wamid-2"]


@pytest.mark.asyncio
async def test_failed_event_waits_for_backoff_before_retry(handler, monkeypatch):
    monkeypatch.setattr(settings, "EVENT_RETRY_INTERVAL_SECONDS", 30)
    handler.fail_once.add("wamid-3")
    event_id, _ = await ingest(message_body("wamid-3"))
    await events.process_event(event_id)

    assert await events.reprocess_pending() == 0
    assert (await stored(event_id))["state"] == "failed"

    await Database.collection(COL_WEBHOOK_EVENTS).update_one(
        {"event_id": event_id}, {"$set": {"lease_until": utcnow() - timedelta(seconds=1)}}
    )
    assert await events.reprocess_pending() == 1
    assert handler.replies == ["wamid-3"]


@pytest.mark.asyncio
async def test_event_left_in_processing_with_expired_lease_is_recovered(handler):
    event_id, _ = await ingest(message_body("wamid-4"))
    claimed = await events._claim(event_id)  # a worker takes the lease, then dies
    assert claimed["state"] == "processing"

    # Live lease: nobody else may take it.
    assert await events.process_event(event_id) is False
    assert await events.reprocess_pending() == 0
    assert handler.replies == []

    await Database.collection(COL_WEBHOOK_EVENTS).update_one(
        {"event_id": event_id}, {"$set": {"lease_until": utcnow() - timedelta(seconds=1)}}
    )
    assert await events.reprocess_pending() == 1
    event = await stored(event_id)
    assert event["state"] == "done"
    assert event["attempts"] == 2
    assert handler.replies == ["wamid-4"]


@pytest.mark.asyncio
async def test_stale_worker_cannot_overwrite_a_newer_attempt(handler):
    event_id, _ = await ingest(message_body("wamid-5"))
    stale = await events._claim(event_id)
    await Database.collection(COL_WEBHOOK_EVENTS).update_one(
        {"event_id": event_id}, {"$set": {"lease_until": utcnow() - timedelta(seconds=1)}}
    )
    assert await events.process_event(event_id) is True  # a newer attempt finishes

    await events._mark_failed(stale, RuntimeError("late"))
    assert (await stored(event_id))["state"] == "done"


@pytest.mark.asyncio
async def test_event_is_dead_lettered_after_max_attempts_with_an_alert(handler, alerts, monkeypatch):
    monkeypatch.setattr(settings, "EVENT_RETRY_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(settings, "EVENT_MAX_ATTEMPTS", 3)
    handler.always_fail = True
    event_id, _ = await ingest(message_body("wamid-6"))

    await events.process_event(event_id)
    for _ in range(5):
        await events.reprocess_pending()

    event = await stored(event_id)
    assert event["state"] == "dead"
    assert event["attempts"] == 3
    assert event["last_error"] == "RuntimeError"
    assert len(alerts) == 1
    severity, title, detail = alerts[0]
    assert severity == "error"
    assert "dead" in title
    assert "15550001111" not in detail and "secret" not in detail

    # A repeat delivery of a dead event is acknowledged and not retried.
    _, needs_processing = await ingest(message_body("wamid-6"))
    assert needs_processing is False


@pytest.mark.asyncio
async def test_crash_on_the_last_attempt_is_dead_lettered_by_the_sweeper(handler, alerts, monkeypatch):
    monkeypatch.setattr(settings, "EVENT_MAX_ATTEMPTS", 2)
    event_id, _ = await ingest(message_body("wamid-7"))
    await Database.collection(COL_WEBHOOK_EVENTS).update_one(
        {"event_id": event_id},
        {"$set": {"state": "processing", "attempts": 2, "lease_until": utcnow() - timedelta(seconds=1)}},
    )

    assert await events.reprocess_pending() == 0
    assert (await stored(event_id))["state"] == "dead"
    assert len(alerts) == 1
    assert handler.replies == []


@pytest.mark.asyncio
async def test_persist_stores_raw_event_with_expiry():
    body = message_body("wamid-8")
    event_id, _ = await ingest(body)
    event = await stored(event_id)
    assert event["state"] == "received"
    assert event["attempts"] == 0
    assert event["payload"] == body
    assert as_utc(event["expires_at"]) > utcnow() + timedelta(days=settings.WEBHOOK_EVENT_RETENTION_DAYS - 1)


class Recorder:
    def __init__(self):
        self.calls = []

    async def __call__(self, *args):
        self.calls.append(args)


@pytest.mark.parametrize("field,target", [
    ("message_template_status_update", "template"),
    ("message_template_quality_update", "template"),
    ("phone_number_quality_update", "account"),
    ("account_update", "account"),
    ("account_alerts", "account"),
    ("business_capability_update", "account"),
])
@pytest.mark.asyncio
async def test_dispatch_to_field_handlers(field, target, monkeypatch):
    template_recorder, account_recorder = Recorder(), Recorder()
    monkeypatch.setattr(templates, "handle_template_event", template_recorder)
    monkeypatch.setattr(account_events, "handle_account_event", account_recorder)
    value = {"event": "APPROVED", "id": field}
    body = {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": field, "value": value}]}]}

    event_id, _ = await ingest(body)
    assert await events.process_event(event_id) is True

    expected, other = (
        (template_recorder, account_recorder) if target == "template" else (account_recorder, template_recorder)
    )
    assert expected.calls == [(field, value)]
    assert other.calls == []


@pytest.mark.asyncio
async def test_dispatch_user_preferences(monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(optout, "handle_user_preferences", recorder)
    value = {"user_preferences": [{"category": "marketing_messages"}]}
    body = {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "user_preferences", "value": value}]}]}

    event_id, _ = await ingest(body)
    assert await events.process_event(event_id) is True
    assert recorder.calls == [(value,)]


@pytest.mark.asyncio
async def test_dispatch_messages_and_statuses(handler):
    value = {
        "messages": [{"id": "wamid-9", "type": "text", "from": "15550001111"}],
        "statuses": [{"id": "wamid-out", "status": "delivered"}],
    }
    body = {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": value}]}]}
    event_id, _ = await ingest(body)
    assert await events.process_event(event_id) is True
    assert handler.replies == ["wamid-9"]
    assert handler.statuses[0]["status"] == "delivered"


@pytest.mark.asyncio
async def test_unknown_field_is_ignored_and_completed():
    body = {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "something_new", "value": {}}]}]}
    event_id, _ = await ingest(body)
    assert await events.process_event(event_id) is True
    assert (await stored(event_id))["state"] == "done"


@pytest.mark.asyncio
async def test_a_failing_field_handler_fails_the_event(monkeypatch):
    async def boom(field, value):
        raise ValueError("bad")

    monkeypatch.setattr(templates, "handle_template_event", boom)
    body = {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "message_template_status_update", "value": {}}]}]}
    event_id, _ = await ingest(body)
    assert await events.process_event(event_id) is False
    event = await stored(event_id)
    assert event["state"] == "failed"
    assert event["last_error"] == "ValueError"


@pytest.mark.parametrize("path", sorted(set(events.DISPATCH.values())))
def test_every_dispatch_target_resolves(path):
    assert callable(events.resolve_target(path))


def test_resolve_target_rejects_unknown_path():
    with pytest.raises((ImportError, AttributeError)):
        events.resolve_target("app.services.no_such_module.handler")
