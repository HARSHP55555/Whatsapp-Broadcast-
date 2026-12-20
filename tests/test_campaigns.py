"""Campaign lifecycle, the recipient outbox, claiming and crash recovery."""
import asyncio
from datetime import timedelta

import pytest

from app.config import settings
from app.models.schemas import COL_CAMPAIGN_RECIPIENTS, COL_MESSAGES
from app.services import campaigns
from app.services.database import Database
from app.utils.clock import as_utc, utcnow
from tests.test_outbound_send import insert_contact, insert_template


async def make_campaign(**kwargs):
    kwargs.setdefault("name", "Summer")
    kwargs.setdefault("template_name", "promo")
    kwargs.setdefault("param_map", {"body": ["$name", "SUMMER"]})
    return await campaigns.create_campaign(**kwargs)


async def recipient_rows(campaign):
    return await Database.collection(COL_CAMPAIGN_RECIPIENTS).find(
        {"campaign_id": str(campaign["_id"])}
    ).to_list(length=None)


async def row(recipient):
    return await Database.collection(COL_CAMPAIGN_RECIPIENTS).find_one(
        {"_id": recipient["_id"]}
    )


async def running_campaign_with_recipients(count=1):
    campaign = await make_campaign()
    await insert_template()
    for i in range(count):
        await insert_contact(phone=f"+9198765432{i:02d}")
    await campaigns.enqueue_audience(campaign["_id"])
    await campaigns.start_campaign(campaign["_id"])
    return campaign


@pytest.mark.asyncio
async def test_create_defaults_and_lifecycle():
    campaign = await make_campaign()
    assert campaign["status"] == campaigns.CAMPAIGN_DRAFT
    assert campaign["default_language"] == settings.DEFAULT_TEMPLATE_LANGUAGE

    assert await campaigns.start_campaign(campaign["_id"]) == "running"
    await campaigns.pause_campaign(campaign["_id"])
    assert (await campaigns.get_campaign(campaign["_id"]))["status"] == "paused"
    assert await campaigns.start_campaign(str(campaign["_id"])) == "running"


@pytest.mark.asyncio
async def test_a_future_schedule_starts_as_scheduled():
    later = utcnow() + timedelta(hours=3)
    campaign = await make_campaign(schedule_at=later)
    assert await campaigns.start_campaign(campaign["_id"]) == "scheduled"
    # Not claimable before it is due.
    await insert_template()
    await insert_contact()
    await campaigns.enqueue_audience(campaign["_id"])
    assert await campaigns.claim_next_recipient() is None
    claimed = await campaigns.claim_next_recipient(now=later + timedelta(minutes=1))
    assert claimed is not None
    assert (await campaigns.get_campaign(campaign["_id"]))["status"] == "running"


@pytest.mark.asyncio
async def test_invalid_lifecycle_transitions_are_rejected():
    campaign = await make_campaign()
    with pytest.raises(ValueError):
        await campaigns.pause_campaign(campaign["_id"])
    await campaigns.cancel_campaign(campaign["_id"])
    with pytest.raises(ValueError):
        await campaigns.start_campaign(campaign["_id"])
    with pytest.raises(ValueError):
        await campaigns.cancel_campaign(campaign["_id"])
    with pytest.raises(ValueError):
        await campaigns.start_campaign("000000000000000000000000")


@pytest.mark.asyncio
async def test_enqueue_is_idempotent_and_resolves_params():
    campaign = await make_campaign()
    await insert_contact(phone="+919876543210", name="Asha")
    await insert_contact(phone="+919876543211", name="Ravi")
    await insert_contact(
        phone="+919876543212", opt_in={"status": "pending", "categories": []}
    )

    first = await campaigns.enqueue_audience(campaign["_id"])
    second = await campaigns.enqueue_audience(campaign["_id"])

    assert first == {"added": 2, "existing": 0}
    assert second == {"added": 0, "existing": 2}
    rows = await recipient_rows(campaign)
    assert {r["params"]["body"][0] for r in rows} == {"Asha", "Ravi"}
    assert all(r["state"] == "queued" and r["attempts"] == 0 for r in rows)


@pytest.mark.asyncio
async def test_enqueue_uses_a_custom_audience_filter():
    campaign = await make_campaign(audience={"attributes.list": "vip"})
    await insert_contact(phone="+919876543210", attributes={"list": "vip"})
    await insert_contact(phone="+919876543211", attributes={"list": "other"})
    result = await campaigns.enqueue_audience(campaign["_id"])
    assert result["added"] == 1


@pytest.mark.asyncio
async def test_audience_filters_cannot_run_server_side_code():
    with pytest.raises(ValueError):
        await make_campaign(audience={"$where": "sleep(1000)"})
    campaign = await make_campaign()
    with pytest.raises(ValueError):
        await campaigns.enqueue_audience(
            campaign["_id"], {"$or": [{"$expr": {"$eq": [1, 1]}}]}
        )


def test_resolve_params_reads_contact_fields():
    contact = {"name": "Asha", "attributes": {"city": "Pune"}}
    resolved = campaigns.resolve_params(
        {"body": ["$name", "$attributes.city", "fixed"], "buttons": {"0": "$missing"}},
        contact,
    )
    assert resolved == {
        "body": ["Asha", "Pune", "fixed"], "buttons": {"0": None}
    }


@pytest.mark.asyncio
async def test_template_language_follows_the_contact_when_a_variant_exists():
    await insert_template(language="en_US")
    await insert_template(language="hi")
    hindi = await campaigns.resolve_template("promo", "hi", "en_US")
    assert hindi["language"] == "hi"
    fallback = await campaigns.resolve_template("promo", "fr", "en_US")
    assert fallback["language"] == "en_US"
    assert (await campaigns.resolve_template("promo", None, "en_US"))["language"] == "en_US"
    assert await campaigns.resolve_template("nope", "hi", "en_US") is None


@pytest.mark.asyncio
async def test_dry_run_reports_without_calling_meta_or_writing_rows(fake_meta):
    campaign = await make_campaign(
        audience={"phone_e164": {"$exists": True}},
        param_map={"body": ["$name", "SUMMER"]},
    )
    await insert_template()
    await insert_contact(phone="+919876543210")
    await insert_contact(phone="+919876543211")
    await insert_contact(
        phone="+919876543212", opt_in={"status": "pending", "categories": []}
    )
    await insert_contact(phone="+14155550123")  # US number: no marketing
    await insert_contact(phone="+919876543214", name="")  # empty parameter

    report = await campaigns.dry_run(campaign["_id"])

    assert report["total"] == 5
    assert report["eligible"] == 2
    assert report["skipped"] == {
        "not_opted_in": 1, "us_marketing_blocked": 1, "bad_params": 1
    }
    assert report["new_unique_recipients"] == 2
    assert report["daily_limit"] == 200
    assert report["fits_daily_budget"] is True
    assert fake_meta.requests == []
    assert await recipient_rows(campaign) == []


@pytest.mark.asyncio
async def test_dry_run_flags_an_audience_larger_than_the_budget(monkeypatch):
    monkeypatch.setattr(settings, "DAILY_LIMIT_FALLBACK", 10)
    monkeypatch.setattr(settings, "DAILY_LIMIT_SAFETY_MARGIN", 0.2)  # budget of 2
    campaign = await make_campaign(audience={})
    await insert_template()
    for i in range(3):
        await insert_contact(phone=f"+9198765432{i:02d}")
    report = await campaigns.dry_run(campaign["_id"])
    assert report["daily_remaining"] == 2
    assert report["fits_daily_budget"] is False


@pytest.mark.asyncio
async def test_dry_run_ignores_recipients_already_messaged_today(monkeypatch):
    monkeypatch.setattr(settings, "DAILY_LIMIT_SAFETY_MARGIN", 1.0)
    monkeypatch.setattr(settings, "DAILY_LIMIT_FALLBACK", 1)
    campaign = await make_campaign(audience={})
    await insert_template()
    await insert_contact(phone="+919876543210")
    await Database.collection(COL_MESSAGES).insert_one({
        "direction": "outbound", "to": "919876543210",
        "sent_at": utcnow(), "counts_toward_limit": True,
    })
    report = await campaigns.dry_run(campaign["_id"])
    assert report["new_unique_recipients"] == 0
    assert report["fits_daily_budget"] is True


# Claiming -------------------------------------------------------------


@pytest.mark.asyncio
async def test_claim_marks_the_row_sending_with_a_lease_and_token():
    await running_campaign_with_recipients(1)
    claimed = await campaigns.claim_next_recipient()
    assert claimed["state"] == "sending"
    assert claimed["claim_token"]
    assert as_utc(claimed["lease_until"]) > utcnow()
    assert await campaigns.claim_next_recipient() is None


@pytest.mark.asyncio
async def test_claims_skip_paused_and_cancelled_campaigns():
    campaign = await running_campaign_with_recipients(1)
    await campaigns.pause_campaign(campaign["_id"])
    assert await campaigns.claim_next_recipient() is None
    await campaigns.start_campaign(campaign["_id"])
    await campaigns.cancel_campaign(campaign["_id"])
    assert await campaigns.claim_next_recipient() is None
    assert (await recipient_rows(campaign))[0]["state"] == "cancelled"


@pytest.mark.asyncio
async def test_claim_honors_next_attempt_at():
    campaign = await running_campaign_with_recipients(1)
    claimed = await campaigns.claim_next_recipient()
    soon = utcnow() + timedelta(minutes=10)
    await campaigns.defer_recipient(claimed, soon, "test")
    assert (await row(claimed))["state"] == "deferred"
    assert await campaigns.claim_next_recipient() is None
    again = await campaigns.claim_next_recipient(now=soon + timedelta(seconds=1))
    assert again["_id"] == claimed["_id"]
    assert again["campaign_id"] == str(campaign["_id"])


@pytest.mark.asyncio
async def test_two_claimers_never_get_the_same_recipient():
    await running_campaign_with_recipients(1)
    results = await asyncio.gather(*[campaigns.claim_next_recipient() for _ in range(8)])
    assert len([r for r in results if r is not None]) == 1


@pytest.mark.asyncio
async def test_many_recipients_are_claimed_exactly_once_each():
    await running_campaign_with_recipients(6)
    results = await asyncio.gather(*[campaigns.claim_next_recipient() for _ in range(10)])
    ids = [r["_id"] for r in results if r is not None]
    assert len(ids) == 6
    assert len(set(ids)) == 6


@pytest.mark.asyncio
async def test_mark_send_started_needs_the_claim_token():
    await running_campaign_with_recipients(1)
    claimed = await campaigns.claim_next_recipient()
    stranger = {**claimed, "claim_token": "someone-else"}
    assert await campaigns.mark_send_started(stranger) is False
    assert await campaigns.mark_send_started(claimed) is True
    stored = await row(claimed)
    assert stored["send_started_at"] is not None
    assert stored["attempts"] == 1
    assert claimed["attempts"] == 1


@pytest.mark.asyncio
async def test_updates_from_a_worker_that_lost_its_claim_are_ignored():
    await running_campaign_with_recipients(1)
    claimed = await campaigns.claim_next_recipient()
    stale = {**claimed, "claim_token": "old-token"}
    assert await campaigns.accept_recipient(stale, "wamid.X") is False
    assert (await row(claimed))["state"] == "sending"
    assert await campaigns.accept_recipient(claimed, "wamid.X") is True
    stored = await row(claimed)
    assert stored["state"] == "accepted"
    assert stored["wamid"] == "wamid.X"
    assert stored["claim_token"] is None


# Recovery -------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_lease_without_send_started_goes_back_to_queued():
    await running_campaign_with_recipients(1)
    claimed = await campaigns.claim_next_recipient()
    future = utcnow() + timedelta(seconds=settings.SENDING_LEASE_SECONDS + 5)

    assert await campaigns.recover_stale_leases(utcnow()) == {
        "requeued": 0, "unknown": 0
    }
    assert await campaigns.recover_stale_leases(future) == {
        "requeued": 1, "unknown": 0
    }
    stored = await row(claimed)
    assert stored["state"] == "queued"
    assert stored["claim_token"] is None
    assert (await campaigns.claim_next_recipient()) is not None


@pytest.mark.asyncio
async def test_stale_lease_after_send_started_becomes_unknown_never_requeued():
    await running_campaign_with_recipients(1)
    claimed = await campaigns.claim_next_recipient()
    await campaigns.mark_send_started(claimed)
    future = utcnow() + timedelta(seconds=settings.SENDING_LEASE_SECONDS + 5)

    assert await campaigns.recover_stale_leases(future) == {
        "requeued": 0, "unknown": 1
    }
    stored = await row(claimed)
    assert stored["state"] == "unknown"
    assert stored["unknown_since"] is not None
    assert await campaigns.claim_next_recipient(now=future) is None
    # Recovery is repeatable and does not touch the row again.
    assert await campaigns.recover_stale_leases(future) == {
        "requeued": 0, "unknown": 0
    }


@pytest.mark.asyncio
async def test_reconcile_resolves_an_unknown_recipient():
    campaign = await running_campaign_with_recipients(1)
    claimed = await campaigns.claim_next_recipient()
    await campaigns.mark_send_started(claimed)
    await campaigns.mark_unknown(claimed)
    opaque = f"{campaign['_id']}:{claimed['_id']}"
    await Database.collection(COL_MESSAGES).insert_one({
        "direction": "outbound", "client_ref": opaque, "send_state": "unknown",
        "counts_toward_limit": True,
    })

    assert await campaigns.reconcile_unknown(opaque, "wamid.LATE", "delivered")

    stored = await row(claimed)
    assert stored["state"] == "delivered"
    assert stored["wamid"] == "wamid.LATE"
    message = await Database.collection(COL_MESSAGES).find_one({"wamid": "wamid.LATE"})
    assert message["status"] == "delivered"
    # A replay does nothing.
    assert not await campaigns.reconcile_unknown(opaque, "wamid.LATE", "delivered")


@pytest.mark.asyncio
async def test_reconcile_rejects_bad_input():
    assert not await campaigns.reconcile_unknown("", "w", "sent")
    assert not await campaigns.reconcile_unknown("a:b", "w", "bogus")
    assert not await campaigns.reconcile_unknown("a:b", "w", "sent")


@pytest.mark.asyncio
async def test_stale_unknown_recipients_alert_once(monkeypatch):
    sent = []

    async def fake_alert(severity, title, detail=""):
        sent.append(title)

    monkeypatch.setattr(campaigns, "send_alert", fake_alert)
    await running_campaign_with_recipients(1)
    claimed = await campaigns.claim_next_recipient()
    await campaigns.mark_send_started(claimed)
    await campaigns.mark_unknown(claimed)

    assert await campaigns.sweep_stale_unknown(utcnow()) == 0
    later = utcnow() + timedelta(minutes=settings.UNKNOWN_RECONCILE_MINUTES + 1)
    assert await campaigns.sweep_stale_unknown(later) == 1
    assert await campaigns.sweep_stale_unknown(later) == 0
    assert len(sent) == 1
    assert (await row(claimed))["state"] == "unknown"  # left for an operator


@pytest.mark.asyncio
async def test_finalize_marks_finished_campaigns_done():
    campaign = await running_campaign_with_recipients(1)
    assert await campaigns.finalize_campaigns() == 0
    claimed = await campaigns.claim_next_recipient()
    await campaigns.accept_recipient(claimed, "wamid.1")
    assert await campaigns.finalize_campaigns() == 1
    assert (await campaigns.get_campaign(campaign["_id"]))["status"] == "done"


@pytest.mark.asyncio
async def test_invalid_transitions_are_refused():
    await running_campaign_with_recipients(1)
    claimed = await campaigns.claim_next_recipient()
    with pytest.raises(ValueError):
        await campaigns._finish(claimed, "bogus")
