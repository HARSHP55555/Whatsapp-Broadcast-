import pytest
from bson import ObjectId

from app.models.schemas import (
    COL_ACCOUNT_STATE,
    COL_CAMPAIGN_RECIPIENTS,
    COL_CONTACTS,
    COL_MESSAGES,
    COL_SUPPRESSIONS,
)
from app.services import contacts, status
from app.services.database import Database
from app.services.suppression import is_suppressed
from app.utils.clock import utcnow

CAMPAIGN_ID = ObjectId()
WAMID = "wamid.OUT1"


async def _setup(state="accepted", with_wamid=True, message_status="accepted"):
    """One contact, one campaign recipient and one outbound message."""
    contact, _ = await contacts.upsert_contact(phone_e164="+919876543210")
    await contacts.record_opt_in(
        contact["_id"], "web", "agree", utcnow(), ["marketing", "utility"]
    )
    recipient_id = ObjectId()
    recipient = {
        "_id": recipient_id,
        "campaign_id": CAMPAIGN_ID,
        "contact_id": contact["_id"],
        "phone_e164": "+919876543210",
        "state": state,
    }
    message = {
        "direction": "outbound",
        "client_ref": f"{CAMPAIGN_ID}:{recipient_id}",
        "to": "919876543210",
        "campaign_id": str(CAMPAIGN_ID),
        "recipient_id": str(recipient_id),
        "status": message_status,
    }
    if with_wamid:
        recipient["wamid"] = WAMID
        message["wamid"] = WAMID
    await Database.collection(COL_CAMPAIGN_RECIPIENTS).insert_one(recipient)
    await Database.collection(COL_MESSAGES).insert_one(message)
    return contact, recipient_id


def _status(kind, timestamp, **extra):
    event = {"id": WAMID, "status": kind, "timestamp": timestamp, "recipient_id": "919876543210"}
    event.update(extra)
    return event


async def _message():
    return await Database.collection(COL_MESSAGES).find_one({"wamid": WAMID})


async def _recipient(recipient_id):
    return await Database.collection(COL_CAMPAIGN_RECIPIENTS).find_one(
        {"_id": recipient_id}
    )


@pytest.mark.asyncio
async def test_status_progression_updates_message_and_recipient():
    _, rid = await _setup()

    await status.process_status(_status("sent", "1"))
    await status.process_status(_status("delivered", "2", pricing={
        "billable": True, "pricing_model": "PMP", "category": "marketing", "type": "regular",
        "extra": "ignored",
    }))
    await status.process_status(_status("read", "3"))

    message = await _message()
    assert message["status"] == "read"
    assert [h["status"] for h in message["status_history"]] == ["sent", "delivered", "read"]
    assert message["pricing"] == {
        "billable": True, "pricing_model": "PMP", "category": "marketing", "type": "regular",
    }
    recipient = await _recipient(rid)
    assert recipient["state"] == "read"
    assert recipient["timestamps"] == {"sent": "1", "delivered": "2", "read": "3"}


@pytest.mark.asyncio
async def test_replayed_status_changes_nothing():
    _, rid = await _setup()

    for _ in range(3):
        await status.process_status(_status("delivered", "2"))

    message = await _message()
    assert len(message["status_history"]) == 1
    assert message["status"] == "delivered"
    assert (await _recipient(rid))["state"] == "delivered"


@pytest.mark.asyncio
async def test_out_of_order_statuses_keep_the_highest_rank():
    _, rid = await _setup()

    await status.process_status(_status("read", "3"))
    await status.process_status(_status("delivered", "2"))
    await status.process_status(_status("sent", "1"))

    assert (await _message())["status"] == "read"
    assert (await _recipient(rid))["state"] == "read"


@pytest.mark.asyncio
async def test_failed_after_delivered_is_ignored_and_does_not_suppress():
    contact, rid = await _setup()
    await status.process_status(_status("delivered", "2"))

    await status.process_status(_status(
        "failed", "3", errors=[{"code": 131050, "title": "Opted out"}]
    ))

    assert (await _message())["status"] == "delivered"
    assert (await _recipient(rid))["state"] == "delivered"
    stored = await Database.collection(COL_CONTACTS).find_one({"_id": contact["_id"]})
    assert not is_suppressed(stored)


@pytest.mark.asyncio
async def test_failed_131050_suppresses_marketing_once():
    contact, rid = await _setup()
    event = _status(
        "failed", "2",
        errors=[{"code": 131050, "title": "User opted out", "error_data": {"details": "stopped"}}],
    )

    await status.process_status(event)
    await status.process_status(event)

    stored = await Database.collection(COL_CONTACTS).find_one({"_id": contact["_id"]})
    assert is_suppressed(stored, "marketing")
    assert not is_suppressed(stored, "utility")
    assert await Database.collection(COL_SUPPRESSIONS).count_documents({}) == 1
    message = await _message()
    assert message["status"] == "failed"
    assert len(message["errors"]) == 1
    recipient = await _recipient(rid)
    assert recipient["state"] == "failed"
    assert recipient["error"] == {
        "code": 131050, "title": "User opted out", "details": "stopped", "kind": "OPT_OUT",
    }


@pytest.mark.asyncio
async def test_failed_131049_sets_a_marketing_block_without_suppressing():
    contact, _ = await _setup()

    await status.process_status(_status("failed", "2", errors=[{"code": 131049}]))

    stored = await Database.collection(COL_CONTACTS).find_one({"_id": contact["_id"]})
    assert stored["marketing_blocked_until"] is not None
    assert is_suppressed(stored, "marketing")
    assert not is_suppressed(stored, "utility")
    assert not stored.get("suppressed")
    assert await Database.collection(COL_SUPPRESSIONS).count_documents({}) == 0


@pytest.mark.asyncio
async def test_repeated_undeliverable_failures_suppress_the_contact():
    contact, _ = await _setup()
    assert status.UNDELIVERABLE_SUPPRESS_THRESHOLD == 3
    collection = Database.collection(COL_CONTACTS)

    for index in range(3):
        wamid = f"wamid.U{index}"
        await Database.collection(COL_MESSAGES).insert_one({
            "wamid": wamid, "direction": "outbound", "to": "919876543210",
            "campaign_id": "c", "recipient_id": "r", "status": "accepted",
        })
        await status.process_status({
            "id": wamid, "status": "failed", "timestamp": str(index),
            "recipient_id": "919876543210", "errors": [{"code": 131026}],
        })
        stored = await collection.find_one({"_id": contact["_id"]})
        assert bool(stored.get("suppressed")) is (index == 2)
    assert stored["undeliverable_count"] == 3


@pytest.mark.asyncio
async def test_account_level_failure_opens_the_circuit_and_alerts(monkeypatch):
    alerts = []

    async def fake_alert(severity, title, detail=""):
        alerts.append((severity, title, detail))

    monkeypatch.setattr(status, "send_alert", fake_alert)
    await _setup()

    await status.process_status(_status("failed", "2", errors=[{"code": 131048, "title": "Spam"}]))
    await status.process_status(_status("failed", "3", errors=[{"code": 131048, "title": "Spam"}]))

    state = await Database.collection(COL_ACCOUNT_STATE).find_one({"_id": "primary"})
    assert state["circuit"]["open"] is True
    assert state["circuit"]["code"] == 131048
    assert len(alerts) == 1
    assert "919876543210" not in repr(alerts)


@pytest.mark.asyncio
async def test_unknown_recipient_is_resolved_through_the_opaque_data():
    _, rid = await _setup(state="unknown", with_wamid=False, message_status=None)

    await status.process_status(
        _status("delivered", "5", biz_opaque_callback_data=f"{CAMPAIGN_ID}:{rid}")
    )

    recipient = await _recipient(rid)
    assert recipient["state"] == "delivered"
    assert recipient["wamid"] == WAMID
    message = await _message()
    assert message["status"] == "delivered"
    assert message["wamid"] == WAMID

    # A replay finds everything by wamid and changes nothing.
    await status.process_status(
        _status("delivered", "5", biz_opaque_callback_data=f"{CAMPAIGN_ID}:{rid}")
    )
    assert len((await _message())["status_history"]) == 1


@pytest.mark.asyncio
async def test_status_arriving_before_the_send_returns_is_applied():
    """A 'sending' row jumps straight to delivered when the webhook is first."""
    _, rid = await _setup(state="sending", with_wamid=False, message_status=None)

    await status.process_status(
        _status("sent", "1", biz_opaque_callback_data=f"{CAMPAIGN_ID}:{rid}")
    )

    assert (await _recipient(rid))["state"] == "sent"


@pytest.mark.asyncio
async def test_opaque_data_for_another_campaign_or_attempt_is_not_applied():
    _, rid = await _setup(state="unknown", with_wamid=False, message_status=None)

    await status.process_status(
        _status("delivered", "5", biz_opaque_callback_data=f"{ObjectId()}:{rid}")
    )
    assert (await _recipient(rid))["state"] == "unknown"

    await Database.collection(COL_CAMPAIGN_RECIPIENTS).update_one(
        {"_id": rid}, {"$set": {"wamid": "wamid.OLD"}}
    )
    await status.process_status(
        _status("delivered", "6", biz_opaque_callback_data=f"{CAMPAIGN_ID}:{rid}")
    )
    assert (await _recipient(rid))["state"] == "unknown"


@pytest.mark.asyncio
async def test_untracked_or_malformed_status_is_ignored():
    await status.process_status({"id": "wamid.NOPE", "status": "delivered", "timestamp": "1"})
    await status.process_status({"status": "delivered"})
    await status.process_status({"id": "x"})
    assert await Database.collection(COL_MESSAGES).count_documents({}) == 0


@pytest.mark.asyncio
async def test_handler_process_status_delegates_and_reraises(monkeypatch):
    from app.services import message_handler

    handler = message_handler.MessageHandler()
    _, rid = await _setup()
    await handler.process_status(_status("sent", "1"))
    assert (await _recipient(rid))["state"] == "sent"

    async def boom(_):
        raise RuntimeError("db down")

    monkeypatch.setattr(message_handler.status_service, "process_status", boom)
    with pytest.raises(RuntimeError):
        await handler.process_status(_status("read", "2"))
