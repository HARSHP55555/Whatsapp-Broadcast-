import pytest

from app.config import settings
from app.models.schemas import COL_CONTACTS, COL_SUPPRESSIONS
from app.services import contacts, optout
from app.services.database import Database
from app.services.message_handler import MessageHandler
from app.services.suppression import is_suppressed
from app.utils.clock import utcnow


class FakeWhatsApp:
    def __init__(self):
        self.sent = []
        self.menus = []
        self.fail = False

    async def mark_as_read(self, message_id):
        return {}

    async def send_text_message(self, to, message, preview_url=False):
        if self.fail:
            raise RuntimeError("send failed")
        self.sent.append((to, message))
        return {"messages": [{"id": "out"}]}

    async def send_list(self, to, body_text, button_text, sections, **kwargs):
        self.menus.append(to)
        return {}


def _handler():
    handler = MessageHandler()
    handler.whatsapp = FakeWhatsApp()
    return handler


def _text(message_id, body, sender="919876543210"):
    return {
        "id": message_id,
        "from": sender,
        "timestamp": "1700000000",
        "type": "text",
        "text": {"body": body},
    }


async def _opted_in_contact():
    contact, _ = await contacts.upsert_contact(phone_e164="+919876543210")
    await contacts.record_opt_in(
        contact["_id"], "web", "agree", utcnow(), ["marketing", "utility"]
    )
    return contact


async def _load(contact_id):
    return await Database.collection(COL_CONTACTS).find_one({"_id": contact_id})


@pytest.mark.parametrize(
    "text", ["stop", "STOP", "Stop", " unsubscribe ", "UnSubscribe", "stop.", "quit", "end"]
)
def test_opt_out_keywords_match_ignoring_case_and_whitespace(text):
    assert optout.is_opt_out_keyword(text)


@pytest.mark.parametrize(
    "text", ["stop talking nonsense", "please stop", "", None, "menu", "stopp", "don't stop"]
)
def test_other_text_is_not_an_opt_out(text):
    assert not optout.is_opt_out_keyword(text)


def test_keywords_come_from_settings(monkeypatch):
    monkeypatch.setattr(settings, "OPT_OUT_KEYWORDS", "basta, Arret ")
    assert optout.is_opt_out_keyword("ARRET")
    assert not optout.is_opt_out_keyword("stop")


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["STOP", "Stop", " unsubscribe "])
async def test_stop_variants_suppress_and_send_one_confirmation(body):
    handler = _handler()
    contact = await _opted_in_contact()

    await handler.process_message(_text("wamid-1", body), {})

    stored = await _load(contact["_id"])
    assert stored["suppressed"] is True
    assert is_suppressed(stored, "utility")
    assert is_suppressed(stored, "marketing")
    assert handler.whatsapp.sent == [("919876543210", optout.OPT_OUT_CONFIRMATION)]
    assert handler.whatsapp.menus == []


@pytest.mark.asyncio
async def test_second_stop_sends_nothing_more():
    handler = _handler()
    await _opted_in_contact()

    await handler.process_message(_text("wamid-1", "STOP"), {})
    await handler.process_message(_text("wamid-2", "stop"), {})
    await handler.process_message(_text("wamid-3", " Unsubscribe "), {})

    assert len(handler.whatsapp.sent) == 1
    assert await Database.collection(COL_SUPPRESSIONS).count_documents({}) == 1


@pytest.mark.asyncio
async def test_stop_inside_a_sentence_is_not_an_opt_out():
    handler = _handler()
    contact = await _opted_in_contact()
    await contacts.touch_inbound(contact["_id"])  # not a first contact

    await handler.process_message(_text("wamid-1", "stop talking nonsense"), {})

    assert not (await _load(contact["_id"])).get("suppressed")
    assert handler.whatsapp.sent[0][1] == "Please select an option from the menu, or type 'menu' to see it again."


@pytest.mark.asyncio
async def test_failed_confirmation_is_released_and_sent_once_on_retry():
    handler = _handler()
    contact = await _opted_in_contact()
    handler.whatsapp.fail = True

    with pytest.raises(RuntimeError):
        await handler.process_message(_text("wamid-1", "STOP"), {})
    assert (await _load(contact["_id"]))["suppressed"] is True
    assert handler.whatsapp.sent == []

    handler.whatsapp.fail = False
    await handler.process_message(_text("wamid-1", "STOP"), {})
    await handler.process_message(_text("wamid-1", "STOP"), {})
    assert len(handler.whatsapp.sent) == 1
    assert await Database.collection(COL_SUPPRESSIONS).count_documents({}) == 1


@pytest.mark.asyncio
async def test_apply_opt_out_without_a_message_flow_sends_once():
    contact = await _opted_in_contact()
    whatsapp = FakeWhatsApp()

    assert await optout.apply_opt_out(contact, "keyword", whatsapp=whatsapp) is True
    assert await optout.apply_opt_out(contact, "keyword", whatsapp=whatsapp) is False
    assert whatsapp.sent == [("919876543210", optout.OPT_OUT_CONFIRMATION)]


def _preference(value, timestamp=1731705721, wa_id="919876543210", user_id=None):
    pref = {
        "wa_id": wa_id,
        "category": "marketing_messages",
        "value": value,
        "timestamp": timestamp,
    }
    if user_id:
        pref["user_id"] = user_id
    return {"messaging_product": "whatsapp", "user_preferences": [pref]}


@pytest.mark.asyncio
async def test_user_preference_stop_blocks_marketing_only_and_resume_restores():
    contact = await _opted_in_contact()

    await optout.handle_user_preferences(_preference("stop"))
    stored = await _load(contact["_id"])
    assert is_suppressed(stored, "marketing")
    assert not is_suppressed(stored, "utility")
    assert "marketing" not in stored["opt_in"]["categories"]

    await optout.handle_user_preferences(_preference("resume", timestamp=1731705800))
    stored = await _load(contact["_id"])
    assert not is_suppressed(stored, "marketing")
    assert "marketing" in stored["opt_in"]["categories"]


@pytest.mark.asyncio
async def test_user_preference_replay_and_out_of_order_are_ignored():
    contact = await _opted_in_contact()

    await optout.handle_user_preferences(_preference("stop", timestamp=2000))
    await optout.handle_user_preferences(_preference("stop", timestamp=2000))
    assert await Database.collection(COL_SUPPRESSIONS).count_documents({}) == 1

    # A resume older than the stop must not lift it.
    await optout.handle_user_preferences(_preference("resume", timestamp=1000))
    assert is_suppressed(await _load(contact["_id"]), "marketing")


@pytest.mark.asyncio
async def test_resume_does_not_lift_a_stop_keyword():
    handler = _handler()
    contact = await _opted_in_contact()
    await handler.process_message(_text("wamid-1", "STOP"), {})

    await optout.handle_user_preferences(_preference("resume"))

    assert (await _load(contact["_id"]))["suppressed"] is True


@pytest.mark.asyncio
async def test_user_preference_stop_for_unknown_contact_records_it_and_bsuid_works():
    await optout.handle_user_preferences(
        _preference("stop", wa_id="", user_id="IN.555")
    )
    stored = await contacts.find_contact(bsuid="IN.555")
    assert stored is not None
    assert is_suppressed(stored, "marketing")


@pytest.mark.asyncio
async def test_other_preference_categories_and_junk_are_ignored():
    contact = await _opted_in_contact()
    await optout.handle_user_preferences({"user_preferences": [
        {"wa_id": "919876543210", "category": "other", "value": "stop", "timestamp": 1},
        "junk",
        {"category": "marketing_messages", "value": "stop"},
    ]})
    await optout.handle_user_preferences({})
    assert not is_suppressed(await _load(contact["_id"]), "marketing")
