"""send_template_message against the fake Meta server."""
from datetime import timedelta

import pytest
import pytest_asyncio

from app.config import settings
from app.models.schemas import (
    COL_ACCOUNT_STATE,
    COL_CONTACTS,
    COL_MESSAGES,
    COL_SUPPRESSIONS,
    COL_TEMPLATES,
)
from app.services import outbound
from app.services.database import Database
from app.services.whatsapp import WhatsAppService
from app.utils.clock import as_utc, utcnow
from tests.test_outbound_payload import make_contact, make_template

PARAMS = {"body": ["Asha", "A1"]}


async def insert_contact(**kwargs):
    contact = make_contact(**kwargs)
    result = await Database.collection(COL_CONTACTS).insert_one(contact)
    contact["_id"] = result.inserted_id
    return contact


async def insert_template(**kwargs):
    template = make_template(**kwargs)
    await Database.collection(COL_TEMPLATES).insert_one(template)
    return template


async def stored_contact(contact):
    return await Database.collection(COL_CONTACTS).find_one({"_id": contact["_id"]})


async def outbound_doc(ref="c1:r1"):
    return await Database.collection(COL_MESSAGES).find_one({"client_ref": ref})


@pytest_asyncio.fixture
async def whatsapp(fake_meta, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_API_MAX_RETRIES", 0)
    service = WhatsAppService()
    yield service
    await service.close()


async def send(contact, template, whatsapp, **kwargs):
    kwargs.setdefault("attempt", 1)
    return await outbound.send_template_message(
        contact, template, PARAMS, "c1", "r1", whatsapp=whatsapp, **kwargs
    )


@pytest.mark.asyncio
async def test_successful_send_persists_the_outbound_document(whatsapp, fake_meta):
    contact = await insert_contact()
    template = await insert_template()

    outcome = await send(contact, template, whatsapp)

    assert outcome.result == outbound.ACCEPTED
    assert outcome.wamid == "wamid.FAKE000001"
    sent = fake_meta.calls("messages")
    assert len(sent) == 1
    assert sent[0].json["biz_opaque_callback_data"] == "c1:r1"
    assert sent[0].json["to"] == "919876543210"
    doc = await outbound_doc()
    assert doc["direction"] == "outbound"
    assert doc["wamid"] == "wamid.FAKE000001"
    assert doc["status"] == "accepted"
    assert doc["send_state"] == "accepted"
    assert doc["counts_toward_limit"] is True
    assert doc["template"] == {
        "name": "promo", "language": "en_US", "category": "marketing"
    }
    assert doc["status_history"][0]["status"] == "accepted"
    refreshed = await stored_contact(contact)
    assert refreshed["last_campaign_wamid"] == "wamid.FAKE000001"
    assert refreshed["last_outbound_at"] is not None


@pytest.mark.asyncio
async def test_outbound_document_is_written_before_the_call(whatsapp, fake_meta):
    contact = await insert_contact()
    template = await insert_template()
    seen = {}

    async def before_send():
        seen["doc"] = await outbound_doc()
        seen["requests"] = len(fake_meta.calls("messages"))
        return True

    await send(contact, template, whatsapp, before_send=before_send)

    assert seen["requests"] == 0
    assert seen["doc"]["send_state"] == "sending"
    assert "wamid" not in seen["doc"]
    assert "status" not in seen["doc"]


@pytest.mark.asyncio
async def test_before_send_refusal_sends_nothing(whatsapp, fake_meta):
    contact = await insert_contact()
    template = await insert_template()

    async def refuse():
        return False

    outcome = await send(contact, template, whatsapp, before_send=refuse)

    assert outcome.result == outbound.ABORTED
    assert fake_meta.calls("messages") == []
    doc = await outbound_doc()
    assert doc["send_state"] == "aborted"
    assert doc["counts_toward_limit"] is False


@pytest.mark.asyncio
async def test_contact_without_opt_in_is_skipped_without_a_request(
    whatsapp, fake_meta
):
    contact = await insert_contact(opt_in={"status": "pending", "categories": []})
    template = await insert_template()

    outcome = await send(contact, template, whatsapp)

    assert outcome.result == outbound.SKIPPED
    assert outcome.reason == "not_opted_in"
    assert fake_meta.calls("messages") == []
    assert await outbound_doc() is None


@pytest.mark.asyncio
async def test_already_accepted_message_is_never_sent_twice(whatsapp, fake_meta):
    contact = await insert_contact()
    template = await insert_template()
    await send(contact, template, whatsapp)

    outcome = await send(contact, template, whatsapp)

    assert outcome.result == outbound.ACCEPTED
    assert outcome.wamid == "wamid.FAKE000001"
    assert len(fake_meta.calls("messages")) == 1


@pytest.mark.asyncio
async def test_held_for_quality_assessment_is_recorded(whatsapp, fake_meta):
    contact = await insert_contact()
    template = await insert_template()
    fake_meta.queue_response("messages", 200, {
        "messaging_product": "whatsapp",
        "contacts": [{"input": "x", "wa_id": "x"}],
        "messages": [{"id": "wamid.HELD", "message_status": "held_for_quality_assessment"}],
    })

    outcome = await send(contact, template, whatsapp)

    assert outcome.message_status == "held_for_quality_assessment"
    assert (await outbound_doc())["meta_message_status"] == "held_for_quality_assessment"


@pytest.mark.asyncio
async def test_131049_defers_24h_and_blocks_marketing(whatsapp, fake_meta):
    contact = await insert_contact()
    template = await insert_template()
    fake_meta.queue_response("messages", 400, fake_meta.error_body(131049))
    now = utcnow().replace(microsecond=0)  # MongoDB keeps milliseconds

    outcome = await send(contact, template, whatsapp, now=now)

    assert outcome.result == outbound.DEFERRED
    assert outcome.retry_at == now + timedelta(hours=24)
    blocked_until = (await stored_contact(contact))["marketing_blocked_until"]
    assert as_utc(blocked_until) == now + timedelta(hours=24)
    # A second attempt before the block ends reaches Meta zero more times.
    again = await outbound.send_template_message(
        await stored_contact(contact), template, PARAMS, "c1", "r1",
        whatsapp=whatsapp, now=now + timedelta(hours=1),
    )
    assert again.result == outbound.DEFERRED
    assert again.reason == "marketing_blocked"
    assert len(fake_meta.calls("messages")) == 1
    doc = await outbound_doc()
    assert doc["send_state"] == "deferred"
    assert doc["counts_toward_limit"] is False


@pytest.mark.asyncio
async def test_repeated_131049_eventually_fails(whatsapp, fake_meta):
    contact = await insert_contact()
    template = await insert_template()
    fake_meta.queue_response("messages", 400, fake_meta.error_body(131049))

    outcome = await send(
        contact, template, whatsapp, attempt=outbound.MAX_DEFER_24H_ATTEMPTS
    )

    assert outcome.result == outbound.FAILED
    assert outcome.error["code"] == 131049


@pytest.mark.asyncio
async def test_131050_fails_and_suppresses_marketing(whatsapp, fake_meta):
    contact = await insert_contact()
    template = await insert_template()
    fake_meta.queue_response("messages", 400, fake_meta.error_body(131050))

    outcome = await send(contact, template, whatsapp)

    assert outcome.result == outbound.FAILED
    assert outcome.error["kind"] == "OPT_OUT"
    refreshed = await stored_contact(contact)
    assert refreshed["opt_out"]["scope"] == "marketing"
    assert "marketing" not in refreshed["opt_in"]["categories"]
    assert await Database.collection(COL_SUPPRESSIONS).count_documents({}) == 1
    doc = await outbound_doc()
    assert doc["status"] == "failed"
    assert doc["errors"][0]["code"] == 131050
    # Utility messages are still allowed after a marketing opt-out.
    ok, _ = outbound.check_eligibility(
        refreshed, make_template(category="UTILITY"), utcnow(), PARAMS
    )
    assert ok


@pytest.mark.asyncio
async def test_repeated_131026_suppresses_after_the_threshold(whatsapp, fake_meta):
    contact = await insert_contact()
    template = await insert_template()
    for attempt in range(1, outbound.UNDELIVERABLE_SUPPRESS_AFTER + 1):
        fake_meta.queue_response("messages", 400, fake_meta.error_body(131026))
        outcome = await outbound.send_template_message(
            await stored_contact(contact), template, PARAMS, "c1", f"r{attempt}",
            whatsapp=whatsapp,
        )
        assert outcome.result == outbound.FAILED
        refreshed = await stored_contact(contact)
        expected = attempt >= outbound.UNDELIVERABLE_SUPPRESS_AFTER
        assert bool(refreshed.get("suppressed")) is expected
        assert refreshed["undeliverable_count"] == attempt


@pytest.mark.asyncio
@pytest.mark.parametrize("code, status", [
    (131048, 400), (131042, 400), (190, 401), (368, 400),
])
async def test_circuit_opens_and_the_recipient_is_requeued(
    whatsapp, fake_meta, code, status
):
    contact = await insert_contact()
    template = await insert_template()
    fake_meta.queue_response("messages", status, fake_meta.error_body(code))

    outcome = await send(contact, template, whatsapp)

    assert outcome.result == outbound.REQUEUE
    state = await Database.collection(COL_ACCOUNT_STATE).find_one({"_id": "primary"})
    assert state["circuit"]["open"] is True
    assert state["circuit"]["code"] == code
    assert (await outbound_doc())["counts_toward_limit"] is False


@pytest.mark.asyncio
async def test_throttle_defers_with_backoff(whatsapp, fake_meta):
    contact = await insert_contact()
    template = await insert_template()
    fake_meta.queue_response("messages", 429, fake_meta.error_body(130429))
    now = utcnow()

    outcome = await send(contact, template, whatsapp, now=now, attempt=2)

    assert outcome.result == outbound.DEFERRED
    assert outcome.reason == "throttled"
    # 4^2 = 16 s plus up to 50 % jitter, never less than the classifier delay.
    wait = (outcome.retry_at - now).total_seconds()
    assert 16 <= wait <= 24


@pytest.mark.asyncio
async def test_client_retries_a_throttle_once_then_succeeds(
    fake_meta, monkeypatch
):
    async def no_sleep(seconds):
        return None

    monkeypatch.setattr("app.services.whatsapp._sleep", no_sleep)
    monkeypatch.setattr(settings, "WHATSAPP_API_MAX_RETRIES", 1)
    service = WhatsAppService()
    contact = await insert_contact()
    template = await insert_template()
    fake_meta.queue_response("messages", 429, fake_meta.error_body(130429))
    try:
        outcome = await send(contact, template, service)
    finally:
        await service.close()

    assert outcome.result == outbound.ACCEPTED
    assert len(fake_meta.calls("messages")) == 2


@pytest.mark.asyncio
async def test_5xx_is_unknown_and_never_retried(whatsapp, fake_meta, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_API_MAX_RETRIES", 3)
    contact = await insert_contact()
    template = await insert_template()
    fake_meta.queue_response("messages", 500, fake_meta.error_body(1, "oops"))

    outcome = await send(contact, template, whatsapp)

    assert outcome.result == outbound.UNKNOWN
    assert len(fake_meta.calls("messages")) == 1
    doc = await outbound_doc()
    assert doc["send_state"] == "unknown"
    assert doc["counts_toward_limit"] is True


@pytest.mark.asyncio
async def test_html_error_page_is_unknown(whatsapp, fake_meta):
    contact = await insert_contact()
    template = await insert_template()
    fake_meta.queue_response("messages", 502, text="<html>Bad gateway</html>")

    outcome = await send(contact, template, whatsapp)

    assert outcome.result == outbound.UNKNOWN
    assert len(fake_meta.calls("messages")) == 1


@pytest.mark.asyncio
async def test_timeout_is_unknown_with_exactly_one_request(
    whatsapp, fake_meta, monkeypatch
):
    import asyncio

    async def slow(request):
        await asyncio.sleep(1)
        return 200, {}

    monkeypatch.setattr(settings, "WHATSAPP_API_TIMEOUT_SECONDS", 0.1)
    fake_meta.set_handler("messages", slow)
    contact = await insert_contact()
    template = await insert_template()

    outcome = await send(contact, template, whatsapp)

    assert outcome.result == outbound.UNKNOWN
    assert len(fake_meta.calls("messages")) == 1
    assert (await outbound_doc())["send_state"] == "unknown"


@pytest.mark.asyncio
async def test_connection_refused_means_not_sent_and_is_deferred(fake_meta):
    contact = await insert_contact()
    template = await insert_template()
    service = WhatsAppService(base_url="http://127.0.0.1:1")
    try:
        outcome = await send(contact, template, service)
    finally:
        await service.close()

    assert outcome.result == outbound.DEFERRED
    assert outcome.reason == "connection_failed"
    assert (await outbound_doc())["counts_toward_limit"] is False


@pytest.mark.asyncio
async def test_success_response_without_a_message_id_is_unknown(whatsapp, fake_meta):
    contact = await insert_contact()
    template = await insert_template()
    fake_meta.queue_response("messages", 200, {"messaging_product": "whatsapp"})

    outcome = await send(contact, template, whatsapp)

    assert outcome.result == outbound.UNKNOWN


@pytest.mark.asyncio
async def test_template_paused_error_defers_and_marks_the_template(
    whatsapp, fake_meta
):
    contact = await insert_contact()
    template = await insert_template()
    fake_meta.queue_response("messages", 400, fake_meta.error_body(132015))

    outcome = await send(contact, template, whatsapp)

    assert outcome.result == outbound.DEFERRED
    stored = await Database.collection(COL_TEMPLATES).find_one({"name": "promo"})
    assert stored["status"] == "PAUSED"


@pytest.mark.asyncio
async def test_template_disabled_error_fails_and_marks_the_template(
    whatsapp, fake_meta
):
    contact = await insert_contact()
    template = await insert_template()
    fake_meta.queue_response("messages", 400, fake_meta.error_body(132016))

    outcome = await send(contact, template, whatsapp)

    assert outcome.result == outbound.FAILED
    assert outcome.resync_templates is True
    stored = await Database.collection(COL_TEMPLATES).find_one({"name": "promo"})
    assert stored["status"] == "DISABLED"


@pytest.mark.asyncio
@pytest.mark.parametrize("code, kind", [
    (132000, "BUILDER_BUG"), (132012, "BUILDER_BUG"), (132001, "TEMPLATE_RESYNC"),
    (131047, "WINDOW_CLOSED"), (999999, "FATAL"),
])
async def test_other_errors_fail_without_retry(whatsapp, fake_meta, code, kind):
    contact = await insert_contact()
    template = await insert_template()
    fake_meta.queue_response("messages", 400, fake_meta.error_body(code))

    outcome = await send(contact, template, whatsapp)

    assert outcome.result == outbound.FAILED
    assert outcome.error["kind"] == kind
    assert len(fake_meta.calls("messages")) == 1


@pytest.mark.asyncio
async def test_payload_build_failure_sends_nothing(whatsapp, fake_meta, monkeypatch):
    contact = await insert_contact()
    template = await insert_template()

    def broken(*args, **kwargs):
        raise ValueError("boom")

    monkeypatch.setattr(outbound, "build_template_payload", broken)
    outcome = await send(contact, template, whatsapp)

    assert outcome.result == outbound.FAILED
    assert fake_meta.calls("messages") == []


@pytest.mark.asyncio
async def test_logs_do_not_contain_the_full_phone_number(
    whatsapp, fake_meta, caplog
):
    import logging

    contact = await insert_contact()
    template = await insert_template()
    fake_meta.queue_response("messages", 400, fake_meta.error_body(131050))
    with caplog.at_level(logging.DEBUG, logger="whatsapp_bot"):
        await send(contact, template, whatsapp)
    assert "919876543210" not in caplog.text
