from datetime import timedelta

import pytest
from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.models.schemas import (
    ALL_COLLECTIONS,
    COL_CAMPAIGN_RECIPIENTS,
    COL_CONTACTS,
    COL_MESSAGES,
    COL_TEMPLATES,
    COL_WEBHOOK_EVENTS,
)
from app.services.database import Database
from app.utils.clock import utcnow


@pytest.fixture
def db():
    return Database()


async def _message(message_id):
    return await Database.collection(COL_MESSAGES).find_one({"message_id": message_id})


async def _expire_lease(message_id):
    await Database.collection(COL_MESSAGES).update_one(
        {"message_id": message_id},
        {"$set": {"lease_until": utcnow() - timedelta(seconds=1)}},
    )


def test_collection_returns_named_collection():
    assert Database.collection("contacts").name == "contacts"


@pytest.mark.asyncio
async def test_ensure_indexes_is_repeatable(db):
    await db.ensure_indexes()
    await db.ensure_indexes()


@pytest.mark.asyncio
async def test_ensure_indexes_replaces_the_pre_outbound_message_id_index(db):
    """Old databases hold a plain unique index; MongoDB cannot re-create it as partial."""
    messages = Database.collection(COL_MESSAGES)
    await messages.drop_index("message_id_1")
    await messages.create_index("message_id", unique=True)
    assert "partialFilterExpression" not in (await messages.index_information())["message_id_1"]

    await db.ensure_indexes()

    assert "partialFilterExpression" in (await messages.index_information())["message_id_1"]


# Claim lease

@pytest.mark.asyncio
async def test_claim_is_refused_while_lease_is_live(db):
    assert await db.claim_message("m1") is True
    assert await db.claim_message("m1") is False


@pytest.mark.asyncio
async def test_claim_is_allowed_after_lease_expiry(db):
    assert await db.claim_message("m1") is True
    await _expire_lease("m1")
    assert await db.claim_message("m1") is True
    assert (await _message("m1"))["attempts"] == 2
    # the new lease is live again
    assert await db.claim_message("m1") is False


@pytest.mark.asyncio
async def test_claim_is_refused_after_complete(db):
    assert await db.claim_message("m1") is True
    await db.complete_message("m1")
    assert await db.claim_message("m1") is False
    await _expire_lease("m1")
    assert await db.claim_message("m1") is False
    assert (await _message("m1"))["state"] == "done"


@pytest.mark.asyncio
async def test_release_allows_immediate_reclaim(db):
    assert await db.claim_message("m1") is True
    await db.release_message("m1")
    assert await db.claim_message("m1") is True


@pytest.mark.asyncio
async def test_release_does_not_reopen_a_completed_message(db):
    await db.claim_message("m1")
    await db.complete_message("m1")
    await db.release_message("m1")
    assert await db.claim_message("m1") is False


@pytest.mark.asyncio
async def test_claimed_document_is_inbound_with_ttl_and_aware_clock(db):
    await db.claim_message("m1")
    doc = await _message("m1")
    assert doc["direction"] == "inbound"
    assert doc["state"] == "processing"
    expected = timedelta(days=settings.INBOUND_MESSAGE_RETENTION_DAYS)
    assert doc["expires_at"] - doc["created_at"] == expected


# save_message

@pytest.mark.asyncio
async def test_save_message_does_not_overwrite_created_at(db):
    await db.claim_message("m1")
    created = (await _message("m1"))["created_at"]
    await db.save_message({"message_id": "m1", "from": "1555", "type": "text"})
    await db.save_message({"message_id": "m1", "from": "1555", "type": "text",
                           "created_at": utcnow() + timedelta(days=1)})
    doc = await _message("m1")
    assert doc["created_at"] == created
    assert doc["from"] == "1555"
    assert doc["state"] == "processing"  # claim fields are kept


@pytest.mark.asyncio
async def test_save_message_inserts_new_document(db):
    await db.save_message({"message_id": "m9", "type": "text"})
    doc = await _message("m9")
    assert doc["created_at"] == doc["updated_at"]


# Unique constraints

@pytest.mark.asyncio
async def test_unique_constraints():
    contacts = Database.collection(COL_CONTACTS)
    await contacts.insert_one({"phone_e164": "+911111111111"})
    await contacts.insert_one({"name": "no identifiers"})
    await contacts.insert_one({"name": "no identifiers either"})
    with pytest.raises(DuplicateKeyError):
        await contacts.insert_one({"phone_e164": "+911111111111"})
    await contacts.insert_one({"bsuid": "US.123"})
    with pytest.raises(DuplicateKeyError):
        await contacts.insert_one({"bsuid": "US.123"})

    templates = Database.collection(COL_TEMPLATES)
    await templates.insert_one({"name": "promo", "language": "en_US"})
    await templates.insert_one({"name": "promo", "language": "hi"})
    with pytest.raises(DuplicateKeyError):
        await templates.insert_one({"name": "promo", "language": "en_US"})

    recipients = Database.collection(COL_CAMPAIGN_RECIPIENTS)
    await recipients.insert_one({"campaign_id": "c1", "contact_id": "k1"})
    await recipients.insert_one({"campaign_id": "c1", "contact_id": "k2"})
    with pytest.raises(DuplicateKeyError):
        await recipients.insert_one({"campaign_id": "c1", "contact_id": "k1"})

    events = Database.collection(COL_WEBHOOK_EVENTS)
    await events.insert_one({"event_id": "abc"})
    with pytest.raises(DuplicateKeyError):
        await events.insert_one({"event_id": "abc"})


@pytest.mark.asyncio
async def test_outbound_message_identifiers_are_unique_when_present():
    messages = Database.collection(COL_MESSAGES)
    await messages.insert_one({"direction": "outbound", "client_ref": "c1:r1"})
    await messages.insert_one({"direction": "outbound", "client_ref": "c1:r2"})
    await messages.insert_one({"direction": "outbound"})
    await messages.insert_one({"direction": "outbound"})
    with pytest.raises(DuplicateKeyError):
        await messages.insert_one({"client_ref": "c1:r1"})
    await messages.insert_one({"wamid": "wamid.A"})
    with pytest.raises(DuplicateKeyError):
        await messages.insert_one({"wamid": "wamid.A"})


def test_every_collection_name_is_unique():
    assert len(set(ALL_COLLECTIONS)) == len(ALL_COLLECTIONS)


# wamid-keyed status updates

async def _outbound(status=None):
    doc = {"direction": "outbound", "wamid": "wamid.1", "client_ref": "c:r"}
    if status:
        doc["status"] = status
    await Database.collection(COL_MESSAGES).insert_one(doc)


@pytest.mark.asyncio
async def test_status_progresses_and_keeps_history(db):
    await _outbound()
    assert await db.update_message_status_by_wamid("wamid.1", "sent", "1") == "sent"
    assert await db.update_message_status_by_wamid("wamid.1", "delivered", "2") == "delivered"
    assert await db.update_message_status_by_wamid("wamid.1", "read", "3") == "read"
    doc = await Database.collection(COL_MESSAGES).find_one({"wamid": "wamid.1"})
    assert doc["status"] == "read"
    assert [h["status"] for h in doc["status_history"]] == ["sent", "delivered", "read"]
    assert all(h["applied"] for h in doc["status_history"])


@pytest.mark.asyncio
async def test_late_sent_does_not_overwrite_delivered(db):
    await _outbound("delivered")
    assert await db.update_message_status_by_wamid("wamid.1", "sent", "1") == "delivered"
    doc = await Database.collection(COL_MESSAGES).find_one({"wamid": "wamid.1"})
    assert doc["status"] == "delivered"
    assert doc["status_history"][0]["applied"] is False


@pytest.mark.asyncio
async def test_read_without_delivered_is_valid(db):
    await _outbound("sent")
    assert await db.update_message_status_by_wamid("wamid.1", "read", "1") == "read"


@pytest.mark.asyncio
async def test_failed_after_read_is_ignored_but_failed_after_sent_records_errors(db):
    await _outbound("read")
    errors = [{"code": 131050, "title": "x"}]
    assert await db.update_message_status_by_wamid("wamid.1", "failed", "1", errors=errors) == "read"
    doc = await Database.collection(COL_MESSAGES).find_one({"wamid": "wamid.1"})
    assert "errors" not in doc

    await Database.collection(COL_MESSAGES).delete_many({})
    await _outbound("sent")
    assert await db.update_message_status_by_wamid("wamid.1", "failed", "1", errors=errors) == "failed"
    doc = await Database.collection(COL_MESSAGES).find_one({"wamid": "wamid.1"})
    assert doc["errors"] == errors


@pytest.mark.asyncio
async def test_pricing_is_stored(db):
    await _outbound()
    pricing = {"billable": True, "category": "marketing"}
    await db.update_message_status_by_wamid("wamid.1", "sent", "1", pricing=pricing)
    doc = await Database.collection(COL_MESSAGES).find_one({"wamid": "wamid.1"})
    assert doc["pricing"] == pricing


@pytest.mark.asyncio
async def test_status_for_unknown_wamid_returns_none(db):
    assert await db.update_message_status_by_wamid("wamid.none", "sent", "1") is None