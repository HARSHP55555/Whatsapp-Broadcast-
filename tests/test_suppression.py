from datetime import timedelta

import pytest

from app.models.schemas import COL_CONTACTS, COL_SUPPRESSIONS
from app.services.database import Database
from app.services.suppression import is_suppressed, set_marketing_block, suppress_contact
from app.utils.clock import utcnow


async def _add_contact(**fields):
    doc = {
        "phone_e164": "+919876543210",
        "opt_in": {"status": "opted_in", "categories": ["marketing", "utility"]},
    }
    doc.update(fields)
    result = await Database.collection(COL_CONTACTS).insert_one(doc)
    return result.inserted_id


async def _load(contact_id):
    return await Database.collection(COL_CONTACTS).find_one({"_id": contact_id})


def test_clean_contact_is_not_suppressed():
    contact = {"opt_in": {"status": "opted_in"}}
    assert not is_suppressed(contact)
    assert not is_suppressed({})


@pytest.mark.asyncio
async def test_suppress_all_blocks_every_category():
    contact_id = await _add_contact()
    assert await suppress_contact(contact_id, "user_opt_out", source="keyword")

    contact = await _load(contact_id)
    assert contact["suppressed"] is True
    assert contact["suppressed_reason"] == "user_opt_out"
    assert contact["opt_out"]["scope"] == "all"
    assert contact["opt_out"]["channel"] == "keyword"
    assert contact["opt_in"]["status"] == "opted_out"
    for category in ("marketing", "utility", "authentication"):
        assert is_suppressed(contact, category)


@pytest.mark.asyncio
async def test_suppress_accepts_string_id_and_writes_audit_row():
    contact_id = await _add_contact()
    assert await suppress_contact(str(contact_id), "undeliverable", source="meta_131026")

    rows = await Database.collection(COL_SUPPRESSIONS).find({}).to_list(10)
    assert len(rows) == 1
    assert rows[0]["contact_id"] == contact_id
    assert rows[0]["phone_e164"] == "+919876543210"
    assert rows[0]["reason"] == "undeliverable"


@pytest.mark.asyncio
async def test_suppress_unknown_contact_returns_false():
    assert not await suppress_contact("64b000000000000000000000", "x")
    assert await Database.collection(COL_SUPPRESSIONS).count_documents({}) == 0


@pytest.mark.asyncio
async def test_marketing_scope_keeps_utility_allowed():
    contact_id = await _add_contact()
    await suppress_contact(contact_id, "stop_marketing", scope="marketing")

    contact = await _load(contact_id)
    assert not contact.get("suppressed")
    assert contact["opt_in"]["categories"] == ["utility"]
    assert is_suppressed(contact)  # default category is marketing
    assert is_suppressed(contact, "marketing")
    assert not is_suppressed(contact, "utility")


@pytest.mark.asyncio
async def test_invalid_scope_is_rejected():
    contact_id = await _add_contact()
    with pytest.raises(ValueError):
        await suppress_contact(contact_id, "x", scope="bogus")


@pytest.mark.asyncio
async def test_marketing_block_applies_until_expiry():
    contact_id = await _add_contact()
    assert await set_marketing_block(contact_id, utcnow() + timedelta(hours=24))
    contact = await _load(contact_id)
    assert is_suppressed(contact, "marketing")
    assert not is_suppressed(contact, "utility")

    await set_marketing_block(contact_id, utcnow() - timedelta(minutes=1))
    assert not is_suppressed(await _load(contact_id), "marketing")


@pytest.mark.asyncio
async def test_set_marketing_block_unknown_contact():
    assert not await set_marketing_block("64b000000000000000000000", utcnow())


def test_opted_out_status_is_suppressed_without_flag():
    assert is_suppressed({"opt_in": {"status": "opted_out"}}, "utility")