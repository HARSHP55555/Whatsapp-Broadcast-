import pytest

from app.config import settings
from app.models.schemas import COL_CONTACTS
from app.services import contacts
from app.services.database import Database

HEADER = (
    "phone,name,opt_in_source,opt_in_consent_text,opt_in_timestamp,categories,plan\n"
)
GOOD = (
    "+919876543210,Asha,web_form,I agree to receive offers,2025-01-05T10:00:00Z,"
    "marketing|utility,gold\n"
)


async def _load(contact_id):
    return await Database.collection(COL_CONTACTS).find_one({"_id": contact_id})


@pytest.mark.asyncio
async def test_upsert_creates_then_finds_by_phone_and_links_bsuid():
    contact, created = await contacts.upsert_contact(phone_e164="+919876543210")
    assert created is True
    assert contact["opt_in"]["status"] == "pending"

    again, created = await contacts.upsert_contact(
        phone_e164="+919876543210", bsuid="IN.123", name="Asha"
    )
    assert created is False
    assert again["_id"] == contact["_id"]
    stored = await _load(contact["_id"])
    assert stored["bsuid"] == "IN.123"
    assert stored["name"] == "Asha"
    assert await Database.collection(COL_CONTACTS).count_documents({}) == 1


@pytest.mark.asyncio
async def test_upsert_by_bsuid_only_and_requires_an_identifier():
    contact, created = await contacts.upsert_contact(bsuid="IN.999")
    assert created is True
    assert "phone_e164" not in contact
    found = await contacts.find_contact(bsuid="IN.999")
    assert found["_id"] == contact["_id"]
    with pytest.raises(ValueError):
        await contacts.upsert_contact()


@pytest.mark.asyncio
async def test_record_opt_in_stores_evidence():
    contact, _ = await contacts.upsert_contact(phone_e164="+919876543210")
    from app.utils.clock import utcnow

    now = utcnow()
    assert await contacts.record_opt_in(
        contact["_id"], "web_form", "I agree", now, ["marketing", "marketing", "bogus"]
    )
    stored = await _load(contact["_id"])
    assert stored["opt_in"]["status"] == "opted_in"
    assert stored["opt_in"]["categories"] == ["marketing"]
    assert stored["opt_in"]["source"] == "web_form"
    assert stored["opt_in"]["consent_text"] == "I agree"
    with pytest.raises(ValueError):
        await contacts.record_opt_in(contact["_id"], "s", "t", now, ["bogus"])


@pytest.mark.asyncio
async def test_record_opt_in_does_not_override_an_opt_out_unless_asked():
    from app.services.suppression import suppress_contact
    from app.utils.clock import utcnow

    contact, _ = await contacts.upsert_contact(phone_e164="+919876543210")
    await suppress_contact(contact["_id"], "user_opt_out")
    now = utcnow()
    assert not await contacts.record_opt_in(
        contact["_id"], "web", "agree", now, ["marketing"]
    )
    assert (await _load(contact["_id"]))["suppressed"] is True
    assert await contacts.record_opt_in(
        contact["_id"], "web", "agree", now, ["marketing"], override_suppression=True
    )
    stored = await _load(contact["_id"])
    assert stored["suppressed"] is False
    assert "opt_out" not in stored


@pytest.mark.asyncio
async def test_touch_inbound_sets_last_inbound_at():
    contact, _ = await contacts.upsert_contact(phone_e164="+919876543210")
    assert contact.get("last_inbound_at") is None
    await contacts.touch_inbound(contact["_id"])
    assert (await _load(contact["_id"]))["last_inbound_at"] is not None


@pytest.mark.asyncio
async def test_import_csv_accepts_a_row_with_full_evidence():
    result = await contacts.import_csv(HEADER + GOOD, source_hint="jan-list")
    assert result.accepted == 1
    assert result.rejected == []
    stored = await Database.collection(COL_CONTACTS).find_one(
        {"phone_e164": "+919876543210"}
    )
    assert stored["opt_in"]["status"] == "opted_in"
    assert stored["opt_in"]["categories"] == ["marketing", "utility"]
    assert stored["opt_in"]["source"] == "web_form"
    assert stored["attributes"] == {"plan": "gold"}
    assert stored["import_source"] == "jan-list"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (",Asha,,I agree,2025-01-05T10:00:00Z,marketing,x", "opt_in_source"),
        ("+919876543211,B,web,,2025-01-05T10:00:00Z,marketing,x", "opt_in_consent_text"),
        ("+919876543212,C,web,I agree,,marketing,x", "opt_in_timestamp"),
        ("+919876543213,D,web,I agree,2025-01-05T10:00:00Z,,x", "categories"),
        ("12345,E,web,I agree,2025-01-05T10:00:00Z,marketing,x", "invalid phone"),
        ("+919876543214,F,web,I agree,not-a-date,marketing,x", "invalid opt_in_timestamp"),
        ("+919876543215,G,web,I agree,2025-01-05T10:00:00Z,spam,x", "invalid categories"),
        ("+919876543216,H,web,I agree,2999-01-05T10:00:00Z,marketing,x", "future"),
    ],
)
async def test_import_csv_rejects_rows_without_evidence_or_with_bad_data(row, reason):
    # The first row is valid, so the rejected row is row 3.
    result = await contacts.import_csv(HEADER + GOOD + row + "\n")
    assert result.accepted == 1
    assert len(result.rejected) == 1
    assert result.rejected[0]["row"] == 3
    assert reason in result.rejected[0]["reason"]
    assert await Database.collection(COL_CONTACTS).count_documents({}) == 1


@pytest.mark.asyncio
async def test_import_csv_source_hint_never_replaces_missing_evidence():
    row = "+919876543217,I,,I agree,2025-01-05T10:00:00Z,marketing,x\n"
    result = await contacts.import_csv(HEADER + row, source_hint="file-label")
    assert result.accepted == 0
    assert "opt_in_source" in result.rejected[0]["reason"]


@pytest.mark.asyncio
async def test_import_csv_does_not_re_enable_an_opted_out_contact():
    from app.services.suppression import suppress_contact

    contact, _ = await contacts.upsert_contact(phone_e164="+919876543210")
    await suppress_contact(contact["_id"], "user_opt_out")
    result = await contacts.import_csv(HEADER + GOOD)
    assert result.accepted == 0
    assert result.rejected == [{"row": 2, "reason": "contact has opted out"}]
    assert (await _load(contact["_id"]))["suppressed"] is True


@pytest.mark.asyncio
async def test_import_csv_uses_default_country_code_and_reads_files(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "DEFAULT_COUNTRY_CODE", "91")
    path = tmp_path / "list.csv"
    path.write_text(
        HEADER
        + "09876543210,Asha,web,agree,2025-01-05T10:00:00,marketing,x\n",
        encoding="utf-8",
    )
    result = await contacts.import_csv(str(path))
    assert result.accepted == 1
    assert await Database.collection(COL_CONTACTS).find_one(
        {"phone_e164": "+919876543210"}
    )
