import logging

import pytest
from bson import ObjectId

from app.models.schemas import (
    COL_CAMPAIGN_RECIPIENTS,
    COL_CONTACTS,
    COL_MESSAGES,
)
from app.services import contacts, flow
from app.services.database import Database
from app.services.message_handler import (  # noqa: F401  (re-exports stay importable)
    MENU_OPTIONS,
    WELCOME_MESSAGE,
    MessageHandler,
)
from app.services.suppression import is_suppressed

FALLBACK = "type 'menu'"


class FakeWhatsApp:
    def __init__(self):
        self.sent = []
        self.menus = []
        self.fail_once = False

    async def mark_as_read(self, message_id):
        return {}

    async def send_text_message(self, to, message, preview_url=False):
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("send failed")
        self.sent.append((to, message))
        return {}

    async def send_list(self, to, body_text, button_text, sections, **kwargs):
        self.menus.append(to)
        return {}


def _handler():
    handler = MessageHandler()
    handler.whatsapp = FakeWhatsApp()
    return handler


def _message(message_id, message_type="text", sender="919876543210", **fields):
    message = {
        "id": message_id,
        "from": sender,
        "timestamp": "1700000000",
        "type": message_type,
    }
    message.update(fields)
    return message


def _text(message_id, body, **fields):
    return _message(message_id, text={"body": body}, **fields)


def _button(message_id, payload, text="Tap", **fields):
    return _message(
        message_id, "button", button={"payload": payload, "text": text}, **fields
    )


async def _known_contact(**fields):
    """A contact that has messaged before, so it is not a first contact."""
    contact, _ = await contacts.upsert_contact(phone_e164="+919876543210", **fields)
    await contacts.touch_inbound(contact["_id"])
    return contact


async def _campaign_message(wamid="wamid.CAMP1"):
    """An outbound campaign message and its recipient row."""
    contact = await _known_contact()
    recipient_id = ObjectId()
    campaign_id = ObjectId()
    await Database.collection(COL_CAMPAIGN_RECIPIENTS).insert_one({
        "_id": recipient_id, "campaign_id": campaign_id,
        "contact_id": contact["_id"], "state": "delivered", "wamid": wamid,
    })
    await Database.collection(COL_MESSAGES).insert_one({
        "direction": "outbound", "wamid": wamid, "campaign_id": str(campaign_id),
        "recipient_id": str(recipient_id), "client_ref": f"{campaign_id}:{recipient_id}",
    })
    return contact, recipient_id


def test_flow_names_are_reexported_from_the_handler():
    assert MENU_OPTIONS is flow.MENU_OPTIONS
    assert WELCOME_MESSAGE is flow.WELCOME_MESSAGE
    assert flow.route_selection("shop_now") == MENU_OPTIONS["shop_now"]
    assert flow.route_selection("nope") is None
    assert flow.route_selection(None) is None


@pytest.mark.asyncio
async def test_button_payload_replies_with_the_menu_option_text():
    handler = _handler()
    await _known_contact()

    await handler.process_message(_button("wamid-1", "shop_now"), {})

    assert handler.whatsapp.sent == [("919876543210", MENU_OPTIONS["shop_now"])]
    assert handler.whatsapp.menus == []


@pytest.mark.asyncio
async def test_unknown_button_payload_shows_the_menu():
    handler = _handler()
    await _known_contact()

    await handler.process_message(_button("wamid-1", "something_else"), {})

    assert handler.whatsapp.sent == []
    assert handler.whatsapp.menus == ["919876543210"]


@pytest.mark.asyncio
async def test_stop_button_payload_opts_out():
    handler = _handler()
    contact = await _known_contact()

    await handler.process_message(_button("wamid-1", "stop", text="Stop promotions"), {})

    stored = await Database.collection(COL_CONTACTS).find_one({"_id": contact["_id"]})
    assert is_suppressed(stored, "utility")
    assert len(handler.whatsapp.sent) == 1
    assert "unsubscribed" in handler.whatsapp.sent[0][1]


@pytest.mark.asyncio
async def test_interactive_button_reply_with_stop_id_opts_out():
    handler = _handler()
    contact = await _known_contact()
    message = _message(
        "wamid-1", "interactive",
        interactive={"type": "button_reply", "button_reply": {"id": "STOP", "title": "Stop"}},
    )

    await handler.process_message(message, {})

    stored = await Database.collection(COL_CONTACTS).find_one({"_id": contact["_id"]})
    assert stored["suppressed"] is True


@pytest.mark.asyncio
async def test_list_reply_still_routes_to_the_menu_flow():
    handler = _handler()
    await _known_contact()
    message = _message(
        "wamid-1", "interactive",
        interactive={"type": "list_reply", "list_reply": {"id": "view_offers"}},
    )

    await handler.process_message(message, {})

    assert handler.whatsapp.sent == [("919876543210", MENU_OPTIONS["view_offers"])]


@pytest.mark.asyncio
async def test_campaign_attributed_reply_gets_welcome_and_menu_once():
    handler = _handler()
    contact, recipient_id = await _campaign_message()

    await handler.process_message(
        _text("wamid-1", "yes please", context={"id": "wamid.CAMP1"}), {}
    )

    assert len(handler.whatsapp.sent) == 1
    assert handler.whatsapp.sent[0][1] == WELCOME_MESSAGE
    assert handler.whatsapp.menus == ["919876543210"]
    recipient = await Database.collection(COL_CAMPAIGN_RECIPIENTS).find_one(
        {"_id": recipient_id}
    )
    assert recipient["reply"]["type"] == "text"
    assert recipient["reply"]["payload"] is None
    stored = await Database.collection(COL_CONTACTS).find_one({"_id": contact["_id"]})
    assert stored["last_campaign_wamid"] == "wamid.CAMP1"
    assert stored["welcomed_for_wamid"] == "wamid.CAMP1"

    # A second reply to the same campaign message is not welcomed again.
    await handler.process_message(
        _text("wamid-2", "and another", context={"id": "wamid.CAMP1"}), {}
    )
    assert len(handler.whatsapp.sent) == 2
    assert FALLBACK in handler.whatsapp.sent[1][1]
    assert handler.whatsapp.menus == ["919876543210"]


@pytest.mark.asyncio
async def test_button_tap_on_a_campaign_message_records_attribution():
    handler = _handler()
    _, recipient_id = await _campaign_message()

    await handler.process_message(
        _button("wamid-1", "view_offers", context={"id": "wamid.CAMP1"}), {}
    )

    assert handler.whatsapp.sent == [("919876543210", MENU_OPTIONS["view_offers"])]
    recipient = await Database.collection(COL_CAMPAIGN_RECIPIENTS).find_one(
        {"_id": recipient_id}
    )
    assert recipient["reply"]["payload"] == "view_offers"
    assert recipient["reply"]["type"] == "button"


@pytest.mark.asyncio
async def test_context_that_is_not_a_campaign_message_is_not_attributed():
    handler = _handler()
    await _known_contact()

    await handler.process_message(
        _text("wamid-1", "random words", context={"id": "wamid.BOTREPLY"}), {}
    )

    assert len(handler.whatsapp.sent) == 1
    assert FALLBACK in handler.whatsapp.sent[0][1]
    assert handler.whatsapp.menus == []


@pytest.mark.asyncio
async def test_first_contact_free_text_gets_welcome_and_menu_once():
    handler = _handler()

    await handler.process_message(_text("wamid-1", "do you deliver?"), {})
    await handler.process_message(_text("wamid-2", "and on sundays?"), {})

    assert [m[1] for m in handler.whatsapp.sent][0] == WELCOME_MESSAGE
    assert len(handler.whatsapp.sent) == 2
    assert FALLBACK in handler.whatsapp.sent[1][1]
    assert handler.whatsapp.menus == ["919876543210"]


@pytest.mark.asyncio
async def test_known_contact_unknown_text_keeps_the_menu_hint():
    handler = _handler()
    await _known_contact()

    await handler.process_message(_text("wamid-1", "something else"), {})

    assert len(handler.whatsapp.sent) == 1
    assert FALLBACK in handler.whatsapp.sent[0][1]


@pytest.mark.asyncio
async def test_failed_welcome_is_released_so_the_redelivery_sends_it():
    handler = _handler()
    handler.whatsapp.fail_once = True

    with pytest.raises(RuntimeError):
        await handler.process_message(_text("wamid-1", "hello there"), {})
    await handler.process_message(_text("wamid-1", "hello there"), {})

    assert [m[1] for m in handler.whatsapp.sent] == [WELCOME_MESSAGE]
    assert handler.whatsapp.menus == ["919876543210"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message_type", ["reaction", "sticker", "contacts", "order", "system", "unsupported"]
)
async def test_ignored_types_are_acknowledged_without_a_reply(message_type):
    handler = _handler()

    await handler.process_message(_message("wamid-1", message_type), {})

    assert handler.whatsapp.sent == []
    assert handler.whatsapp.menus == []
    saved = await Database.collection(COL_MESSAGES).find_one({"message_id": "wamid-1"})
    assert saved["state"] == "done"
    assert saved["type"] == message_type


@pytest.mark.asyncio
async def test_bsuid_only_sender_is_identified_and_answered():
    handler = _handler()
    value = {"contacts": [{"user_id": "IN.123456", "profile": {"name": "Asha"}}]}
    message = {
        "id": "wamid-1",
        "from_user_id": "IN.123456",
        "timestamp": "1700000000",
        "type": "text",
        "text": {"body": "hi"},
    }

    await handler.process_message(message, value)

    contact = await contacts.find_contact(bsuid="IN.123456")
    assert contact["name"] == "Asha"
    assert "phone_e164" not in contact
    assert handler.whatsapp.sent[0][0] == "IN.123456"
    assert handler.whatsapp.menus == ["IN.123456"]


@pytest.mark.asyncio
async def test_phone_and_bsuid_resolve_to_one_contact():
    handler = _handler()
    await handler.process_message(_text("wamid-1", "hi"), {})
    message = _text("wamid-2", "hi", from_user_id="IN.777")
    await handler.process_message(message, {})

    assert await Database.collection(COL_CONTACTS).count_documents({}) == 1
    contact = await contacts.find_contact(phone_e164="+919876543210")
    assert contact["bsuid"] == "IN.777"
    assert contact["last_inbound_at"] is not None


@pytest.mark.asyncio
async def test_inbound_message_is_stored_reduced_with_expiry():
    handler = _handler()
    await _known_contact()

    await handler.process_message(
        _text("wamid-1", "my secret address is 12 Main Street", context={"id": "wamid.X"}),
        {},
    )

    saved = await Database.collection(COL_MESSAGES).find_one({"message_id": "wamid-1"})
    assert saved["direction"] == "inbound"
    assert saved["expires_at"] is not None
    assert saved["data"] == {"type": "text", "context_id": "wamid.X"}
    assert "Main Street" not in repr(saved)


@pytest.mark.asyncio
async def test_logs_hold_no_message_text_or_full_number(caplog):
    handler = _handler()
    caplog.set_level(logging.DEBUG, logger="whatsapp_bot")
    logging.getLogger("whatsapp_bot").addHandler(caplog.handler)
    try:
        await _known_contact()
        await handler.process_message(_text("wamid-1", "TOP-SECRET-PHRASE"), {})
        await handler.process_message(_text("wamid-2", "stop"), {})
    finally:
        logging.getLogger("whatsapp_bot").removeHandler(caplog.handler)

    assert caplog.records
    assert "TOP-SECRET-PHRASE" not in caplog.text
    assert "919876543210" not in caplog.text
    assert "3210" in caplog.text


@pytest.mark.asyncio
async def test_failure_releases_the_claim_and_reraises(monkeypatch):
    handler = _handler()
    await _known_contact()

    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(handler.whatsapp, "send_text_message", boom)
    with pytest.raises(RuntimeError):
        await handler.process_message(_text("wamid-1", "something else"), {})
    saved = await Database.collection(COL_MESSAGES).find_one({"message_id": "wamid-1"})
    assert saved["state"] == "failed"
