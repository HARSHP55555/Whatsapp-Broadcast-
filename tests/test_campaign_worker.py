"""Campaign worker: idempotency, crash recovery, gates, circuit breaker, kill switch."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from app.config import settings
from app.models.schemas import (
    COL_CAMPAIGN_RECIPIENTS,
    COL_CONTACTS,
    COL_MESSAGES,
    COL_WORKER_LOCKS,
)
from app.services import account_events, campaigns, outbound
from app.services.database import Database
from app.services.rate_limiter import RateLimiter
from app.services.whatsapp import WhatsAppService
from app.utils.clock import as_utc, utcnow
from app.workers import campaign_worker
from app.workers.campaign_worker import CampaignWorker
from tests.test_outbound_send import insert_contact, insert_template


class SimulatedCrash(BaseException):
    """Kills the worker mid-step. A BaseException escapes every ``except Exception``."""


class OffsetClock:
    """Real time plus an adjustable offset, so tests can move time forward."""

    def __init__(self):
        self.offset = timedelta(0)

    def __call__(self):
        return utcnow() + self.offset

    def advance(self, **kwargs):
        self.offset += timedelta(**kwargs)


class FixedClock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


@pytest.fixture(autouse=True)
def worker_settings(monkeypatch, fake_meta):
    monkeypatch.setattr(settings, "OUTBOUND_ENABLED", True)
    monkeypatch.setattr(settings, "SEND_WINDOW_START_HOUR", 0)
    monkeypatch.setattr(settings, "SEND_WINDOW_END_HOUR", 0)  # no restriction
    monkeypatch.setattr(settings, "SEND_RATE_PER_SECOND", 1000)
    monkeypatch.setattr(settings, "WHATSAPP_API_MAX_RETRIES", 0)


@pytest_asyncio.fixture
async def make_worker():
    created = []

    def factory(clock=None, worker_id=None, sleep=None):
        service = WhatsAppService()
        worker = CampaignWorker(
            whatsapp=service,
            limiter=RateLimiter(clock=clock) if clock else RateLimiter(),
            worker_id=worker_id,
            **({"sleep": sleep} if sleep else {}),
        )
        created.append(service)
        return worker

    yield factory
    for service in created:
        await service.close()


async def setup_campaign(count=1, **campaign_kwargs):
    """A running campaign with ``count`` opted-in recipients."""
    campaign_kwargs.setdefault("name", "Summer")
    campaign_kwargs.setdefault("template_name", "promo")
    campaign_kwargs.setdefault("param_map", {"body": ["$name", "SUMMER"]})
    campaign = await campaigns.create_campaign(**campaign_kwargs)
    await insert_template()
    contacts = [
        await insert_contact(phone=f"+9198765432{i:02d}") for i in range(count)
    ]
    await campaigns.enqueue_audience(campaign["_id"])
    await campaigns.start_campaign(campaign["_id"])
    return campaign, contacts


async def rows():
    return await Database.collection(COL_CAMPAIGN_RECIPIENTS).find({}).to_list(None)


async def states():
    return sorted(r["state"] for r in await rows())


async def drain(worker, limit=50):
    """Run until the worker reports anything but PROCESSED."""
    for _ in range(limit):
        if await worker.run_once() != campaign_worker.PROCESSED:
            return
    raise AssertionError("worker did not go idle")


# Lock -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_lock_is_exclusive_renewable_and_expires():
    now = utcnow()
    assert await campaign_worker.acquire_lock("x", "a", 60, now)
    assert not await campaign_worker.acquire_lock("x", "b", 60, now)
    assert await campaign_worker.acquire_lock("x", "a", 60, now + timedelta(seconds=30))
    assert not await campaign_worker.acquire_lock("x", "b", 60, now + timedelta(seconds=70))
    assert await campaign_worker.acquire_lock("x", "b", 60, now + timedelta(seconds=100))
    await campaign_worker.release_lock("x", "b", now + timedelta(seconds=101))
    assert await campaign_worker.acquire_lock("x", "a", 60, now + timedelta(seconds=102))


@pytest.mark.asyncio
async def test_only_one_worker_is_active(make_worker, fake_meta):
    await setup_campaign(2)
    first, second = make_worker(worker_id="one"), make_worker(worker_id="two")

    assert await first.run_once() == campaign_worker.PROCESSED
    assert await second.run_once() == campaign_worker.STANDBY
    assert len(fake_meta.calls("messages")) == 1
    lock = await Database.collection(COL_WORKER_LOCKS).find_one({"_id": "campaign_worker"})
    assert lock["owner"] == "one"


@pytest.mark.asyncio
async def test_a_standby_worker_takes_over_when_the_lock_expires(make_worker):
    await setup_campaign(2)
    clock = OffsetClock()
    first, second = make_worker(worker_id="one"), make_worker(clock, worker_id="two")
    await first.run_once()
    assert await second.run_once() == campaign_worker.STANDBY
    clock.advance(seconds=campaign_worker.LOCK_TTL_SECONDS + 5)
    assert await second.run_once() == campaign_worker.PROCESSED


# Kill switch and circuit ----------------------------------------------


@pytest.mark.asyncio
async def test_kill_switch_stops_everything(make_worker, fake_meta, monkeypatch):
    await setup_campaign(1)
    monkeypatch.setattr(settings, "OUTBOUND_ENABLED", False)
    worker = make_worker()

    assert await worker.run_once() == campaign_worker.DISABLED
    assert fake_meta.calls("messages") == []
    assert await states() == ["queued"]
    assert await Database.collection(COL_WORKER_LOCKS).count_documents({}) == 0

    monkeypatch.setattr(settings, "OUTBOUND_ENABLED", True)
    assert await worker.run_once() == campaign_worker.PROCESSED


@pytest.mark.asyncio
async def test_an_open_circuit_pauses_all_sending(make_worker, fake_meta):
    await setup_campaign(2)
    worker = make_worker()
    await account_events.open_circuit("test", 190)

    assert await worker.run_once() == campaign_worker.CIRCUIT_OPEN
    assert fake_meta.calls("messages") == []
    assert await states() == ["queued", "queued"]

    await account_events.close_circuit("test")
    await drain(worker)
    assert await states() == ["accepted", "accepted"]


@pytest.mark.asyncio
async def test_a_spam_rate_error_trips_the_circuit_and_keeps_every_recipient(
    make_worker, fake_meta
):
    await setup_campaign(3)
    fake_meta.queue_response("messages", 400, fake_meta.error_body(131048))
    worker = make_worker()

    assert await worker.run_once() == campaign_worker.PROCESSED
    assert await worker.run_once() == campaign_worker.CIRCUIT_OPEN
    assert len(fake_meta.calls("messages")) == 1
    assert await states() == ["queued", "queued", "queued"]
    assert await account_events.is_circuit_open()

    await account_events.close_circuit("operator")
    await drain(worker)
    assert await states() == ["accepted"] * 3
    assert len(fake_meta.calls("messages")) == 4


# Happy path ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_recipient_is_sent_and_the_campaign_finishes(make_worker, fake_meta):
    campaign, _ = await setup_campaign(2)
    worker = make_worker()

    await drain(worker)

    assert await states() == ["accepted", "accepted"]
    sent = fake_meta.calls("messages")
    assert len(sent) == 2
    assert {r.json["to"] for r in sent} == {"919876543200", "919876543201"}
    assert sent[0].json["template"]["components"][0]["parameters"][1]["text"] == "SUMMER"
    for row in await rows():
        assert row["wamid"].startswith("wamid.FAKE")
        assert row["send_started_at"] is not None
        assert row["attempts"] == 1
        message = await Database.collection(COL_MESSAGES).find_one(
            {"client_ref": f"{campaign['_id']}:{row['_id']}"}
        )
        assert message["wamid"] == row["wamid"]
    assert (await campaigns.get_campaign(campaign["_id"]))["status"] == "done"


@pytest.mark.asyncio
async def test_the_global_rate_limit_makes_the_worker_wait(
    make_worker, monkeypatch
):
    monkeypatch.setattr(settings, "SEND_RATE_PER_SECOND", 1)
    await setup_campaign(3)
    clock = FixedClock(datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc))
    waits = []

    async def record_sleep(seconds):
        waits.append(seconds)

    worker = make_worker(clock=clock, sleep=record_sleep)
    await drain(worker)

    assert len(waits) == 2
    assert all(w == pytest.approx(1.0) for w in waits)


# Idempotency and crashes ----------------------------------------------


@pytest.mark.asyncio
async def test_two_workers_racing_on_one_recipient_send_exactly_once(
    make_worker, fake_meta, monkeypatch
):
    async def always(*args, **kwargs):
        return True

    monkeypatch.setattr(campaign_worker, "acquire_lock", always)
    await setup_campaign(1)
    first, second = make_worker(), make_worker()

    results = await asyncio.gather(first.run_once(), second.run_once())

    assert sorted(results) == [campaign_worker.IDLE, campaign_worker.PROCESSED]
    assert len(fake_meta.calls("messages")) == 1
    assert await states() == ["accepted"]


@pytest.mark.asyncio
async def test_two_workers_share_a_campaign_without_duplicates(
    make_worker, fake_meta, monkeypatch
):
    async def always(*args, **kwargs):
        return True

    monkeypatch.setattr(campaign_worker, "acquire_lock", always)
    await setup_campaign(6)
    first, second = make_worker(), make_worker()

    await asyncio.gather(drain(first), drain(second))

    sent = fake_meta.calls("messages")
    assert len(sent) == 6
    assert len({r.json["to"] for r in sent}) == 6
    assert await states() == ["accepted"] * 6


@pytest.mark.asyncio
async def test_crash_before_send_started_requeues_and_sends_once(
    make_worker, fake_meta, monkeypatch
):
    await setup_campaign(1)

    async def crash(*args, **kwargs):
        raise SimulatedCrash()

    with monkeypatch.context() as patch:
        patch.setattr(outbound, "_persist_sending", crash)
        with pytest.raises(SimulatedCrash):
            await make_worker(worker_id="doomed").run_once()
    assert fake_meta.calls("messages") == []
    stuck = (await rows())[0]
    assert stuck["state"] == "sending"
    assert stuck["send_started_at"] is None

    clock = OffsetClock()
    clock.advance(minutes=10)  # the dead worker's lock and lease have expired
    survivor = make_worker(clock, worker_id="survivor")
    await drain(survivor)

    assert len(fake_meta.calls("messages")) == 1
    assert await states() == ["accepted"]


@pytest.mark.asyncio
async def test_crash_after_the_http_call_ends_unknown_and_a_webhook_resolves_it(
    make_worker, fake_meta, monkeypatch
):
    campaign, _ = await setup_campaign(1)

    async def crash(*args, **kwargs):
        raise SimulatedCrash()

    with monkeypatch.context() as patch:
        patch.setattr(outbound, "_record_accepted", crash)
        with pytest.raises(SimulatedCrash):
            await make_worker(worker_id="doomed").run_once()
    assert len(fake_meta.calls("messages")) == 1  # Meta saw the request
    stuck = (await rows())[0]
    assert stuck["state"] == "sending"
    assert stuck["send_started_at"] is not None
    assert stuck["wamid"] is None

    clock = OffsetClock()
    clock.advance(minutes=10)
    survivor = make_worker(clock, worker_id="survivor")
    assert await survivor.run_once() == campaign_worker.IDLE
    # Never resent.
    assert len(fake_meta.calls("messages")) == 1
    unknown = (await rows())[0]
    assert unknown["state"] == "unknown"

    # The status webhook echoes biz_opaque_callback_data and carries the wamid.
    opaque = fake_meta.calls("messages")[0].json["biz_opaque_callback_data"]
    assert opaque == f"{campaign['_id']}:{unknown['_id']}"
    assert await campaigns.reconcile_unknown(opaque, "wamid.FAKE000001", "delivered")

    resolved = (await rows())[0]
    assert resolved["state"] == "delivered"
    assert resolved["wamid"] == "wamid.FAKE000001"
    message = await Database.collection(COL_MESSAGES).find_one({"client_ref": opaque})
    assert message["wamid"] == "wamid.FAKE000001"
    assert message["status"] == "delivered"
    assert len(fake_meta.calls("messages")) == 1


@pytest.mark.asyncio
async def test_no_recipient_is_lost_across_crashes(make_worker, fake_meta, monkeypatch):
    await setup_campaign(4)
    first = make_worker(worker_id="w1")
    assert await first.run_once() == campaign_worker.PROCESSED  # recipient 1: sent

    async def crash(*args, **kwargs):
        raise SimulatedCrash()

    with monkeypatch.context() as patch:  # recipient 2: crash after the HTTP call
        patch.setattr(outbound, "_record_accepted", crash)
        with pytest.raises(SimulatedCrash):
            await first.run_once()

    clock = OffsetClock()
    clock.advance(minutes=10)
    second = make_worker(clock, worker_id="w2")
    await drain(second)

    assert await states() == ["accepted", "accepted", "accepted", "unknown"]
    sent = fake_meta.calls("messages")
    assert len(sent) == 4
    assert len({r.json["to"] for r in sent}) == 4


@pytest.mark.asyncio
async def test_a_worker_that_lost_its_lease_does_not_send(make_worker, fake_meta):
    await setup_campaign(1)
    stolen = await campaigns.claim_next_recipient()
    # Another worker recovered the row while this one was still deciding.
    await Database.collection(COL_CAMPAIGN_RECIPIENTS).update_one(
        {"_id": stolen["_id"]}, {"$set": {"claim_token": "someone-else"}}
    )
    worker = make_worker()

    await worker._process(stolen, utcnow())

    assert fake_meta.calls("messages") == []
    assert (await rows())[0]["claim_token"] == "someone-else"


# Error paths ------------------------------------------------------------


@pytest.mark.asyncio
async def test_throttle_defers_and_retries_later(make_worker, fake_meta):
    await setup_campaign(1)
    fake_meta.queue_response("messages", 429, fake_meta.error_body(130429))
    clock = OffsetClock()
    worker = make_worker(clock)

    assert await worker.run_once() == campaign_worker.PROCESSED
    row = (await rows())[0]
    assert row["state"] == "deferred"
    assert row["attempts"] == 1
    assert row["error"]["code"] == 130429
    assert as_utc(row["next_attempt_at"]) > utcnow()
    assert await worker.run_once() == campaign_worker.IDLE  # not due yet
    assert len(fake_meta.calls("messages")) == 1

    clock.advance(minutes=5)
    await drain(worker)
    assert await states() == ["accepted"]
    assert len(fake_meta.calls("messages")) == 2
    assert (await rows())[0]["attempts"] == 2


@pytest.mark.asyncio
async def test_throttling_gives_up_after_the_attempt_limit(make_worker, fake_meta):
    await setup_campaign(1)
    await Database.collection(COL_CAMPAIGN_RECIPIENTS).update_many(
        {}, {"$set": {"attempts": outbound.MAX_ATTEMPTS - 1}}
    )
    fake_meta.queue_response("messages", 429, fake_meta.error_body(130429))
    await make_worker().run_once()
    row = (await rows())[0]
    assert row["state"] == "failed"
    assert row["error"]["details"] == "max attempts reached"


@pytest.mark.asyncio
async def test_131049_defers_the_recipient_for_a_day(make_worker, fake_meta):
    await setup_campaign(1)
    fake_meta.queue_response("messages", 400, fake_meta.error_body(131049))
    clock = OffsetClock()
    worker = make_worker(clock)

    await worker.run_once()
    row = (await rows())[0]
    assert row["state"] == "deferred"
    retry_in = (as_utc(row["next_attempt_at"]) - utcnow()).total_seconds()
    assert 23.9 * 3600 < retry_in <= 24 * 3600
    contact = await Database.collection(COL_CONTACTS).find_one({})
    assert contact["marketing_blocked_until"] is not None

    clock.advance(hours=1)
    assert await worker.run_once() == campaign_worker.IDLE
    clock.advance(hours=24)
    await drain(worker)
    assert await states() == ["accepted"]
    assert len(fake_meta.calls("messages")) == 2


@pytest.mark.asyncio
async def test_131050_fails_the_recipient_and_suppresses_marketing(
    make_worker, fake_meta
):
    await setup_campaign(1)
    fake_meta.queue_response("messages", 400, fake_meta.error_body(131050))
    await make_worker().run_once()
    row = (await rows())[0]
    assert row["state"] == "failed"
    assert row["error"]["code"] == 131050
    assert (await Database.collection(COL_CONTACTS).find_one({}))["opt_out"]["scope"] == (
        "marketing"
    )


@pytest.mark.asyncio
async def test_a_5xx_is_unknown_and_not_resent(make_worker, fake_meta):
    await setup_campaign(1)
    fake_meta.queue_response("messages", 503, fake_meta.error_body(2))
    worker = make_worker()
    await worker.run_once()
    assert await states() == ["unknown"]
    await drain(worker)
    assert len(fake_meta.calls("messages")) == 1
    assert await states() == ["unknown"]


@pytest.mark.asyncio
async def test_a_timeout_is_unknown_and_not_resent(make_worker, fake_meta, monkeypatch):
    async def slow(request):
        await asyncio.sleep(1)
        return 200, {}

    monkeypatch.setattr(settings, "WHATSAPP_API_TIMEOUT_SECONDS", 0.1)
    fake_meta.set_handler("messages", slow)
    await setup_campaign(1)
    worker = make_worker()
    await worker.run_once()
    await drain(worker)
    assert await states() == ["unknown"]
    assert len(fake_meta.calls("messages")) == 1


# Gates ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_contact_who_opted_out_after_enqueue_is_skipped(make_worker, fake_meta):
    await setup_campaign(1)
    await Database.collection(COL_CONTACTS).update_many(
        {}, {"$set": {"suppressed": True}}
    )
    await make_worker().run_once()
    row = (await rows())[0]
    assert row["state"] == "skipped"
    assert row["skip_reason"] == "suppressed"
    assert fake_meta.calls("messages") == []


@pytest.mark.asyncio
async def test_a_contact_without_opt_in_for_the_category_is_skipped(
    make_worker, fake_meta
):
    await setup_campaign(1)
    await Database.collection(COL_CONTACTS).update_many(
        {}, {"$set": {"opt_in.categories": ["utility"]}}
    )
    await make_worker().run_once()
    assert (await rows())[0]["skip_reason"] == "not_opted_in_category"
    assert fake_meta.calls("messages") == []


@pytest.mark.asyncio
async def test_a_missing_template_skips_the_recipient(make_worker, fake_meta):
    await setup_campaign(1)
    await Database.collection("templates").delete_many({})
    await make_worker().run_once()
    assert (await rows())[0]["skip_reason"] == "template_missing"
    assert fake_meta.calls("messages") == []


@pytest.mark.asyncio
async def test_the_contact_language_picks_the_template_variant(make_worker, fake_meta):
    await setup_campaign(1)
    await insert_template(language="hi", body="Namaste {{1}} {{2}}")
    await Database.collection(COL_CONTACTS).update_many({}, {"$set": {"language": "hi"}})
    await make_worker().run_once()
    assert fake_meta.calls("messages")[0].json["template"]["language"]["code"] == "hi"


@pytest.mark.asyncio
async def test_a_paused_template_defers_instead_of_skipping(make_worker, fake_meta):
    await setup_campaign(1)
    await Database.collection("templates").update_many({}, {"$set": {"status": "PAUSED"}})
    await make_worker().run_once()
    row = (await rows())[0]
    assert row["state"] == "deferred"
    assert row["skip_reason"] == "template_paused"
    assert fake_meta.calls("messages") == []


@pytest.mark.asyncio
async def test_marketing_waits_for_the_send_window(
    make_worker, fake_meta, monkeypatch
):
    monkeypatch.setattr(settings, "SEND_WINDOW_START_HOUR", 9)
    monkeypatch.setattr(settings, "SEND_WINDOW_END_HOUR", 21)
    monkeypatch.setattr(settings, "SEND_WINDOW_TIMEZONE", "UTC")
    await setup_campaign(1)
    night = FixedClock(datetime(2026, 6, 1, 23, 0, tzinfo=timezone.utc))
    worker = make_worker(clock=night)

    await worker.run_once()
    row = (await rows())[0]
    assert row["state"] == "deferred"
    assert row["skip_reason"] == "outside_send_window"
    assert as_utc(row["next_attempt_at"]) == datetime(2026, 6, 2, 9, 0, tzinfo=timezone.utc)
    assert row["attempts"] == 0  # waiting does not use up an attempt
    assert fake_meta.calls("messages") == []

    morning = FixedClock(datetime(2026, 6, 2, 9, 30, tzinfo=timezone.utc))
    await drain(make_worker(clock=morning, worker_id="morning"))
    assert await states() == ["accepted"]


@pytest.mark.asyncio
async def test_the_send_window_uses_the_contact_time_zone(
    make_worker, fake_meta, monkeypatch
):
    monkeypatch.setattr(settings, "SEND_WINDOW_START_HOUR", 9)
    monkeypatch.setattr(settings, "SEND_WINDOW_END_HOUR", 21)
    monkeypatch.setattr(settings, "SEND_WINDOW_TIMEZONE", "UTC")
    await setup_campaign(1)
    await Database.collection(COL_CONTACTS).update_many(
        {}, {"$set": {"timezone": "Asia/Kolkata"}}
    )
    # 12:00 UTC is 17:30 in Kolkata (inside) and 08:00 in New York (outside).
    clock = FixedClock(datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc))
    await drain(make_worker(clock=clock))
    assert await states() == ["accepted"]


@pytest.mark.asyncio
async def test_utility_messages_ignore_the_send_window(
    make_worker, fake_meta, monkeypatch
):
    monkeypatch.setattr(settings, "SEND_WINDOW_START_HOUR", 9)
    monkeypatch.setattr(settings, "SEND_WINDOW_END_HOUR", 21)
    monkeypatch.setattr(settings, "SEND_WINDOW_TIMEZONE", "UTC")
    await setup_campaign(1)
    await Database.collection("templates").update_many(
        {}, {"$set": {"category": "UTILITY"}}
    )
    night = FixedClock(datetime(2026, 6, 1, 23, 0, tzinfo=timezone.utc))
    await drain(make_worker(clock=night))
    assert await states() == ["accepted"]


@pytest.mark.asyncio
async def test_a_recently_messaged_contact_is_paced(make_worker, fake_meta):
    await setup_campaign(1)
    await Database.collection(COL_CONTACTS).update_many(
        {}, {"$set": {"last_outbound_at": utcnow()}}
    )
    worker = make_worker()

    await worker.run_once()
    row = (await rows())[0]
    assert row["state"] == "deferred"
    assert row["skip_reason"] == "recipient_pacing"
    wait = (as_utc(row["next_attempt_at"]) - utcnow()).total_seconds()
    assert 4 < wait <= 6
    assert fake_meta.calls("messages") == []


@pytest.mark.asyncio
async def test_the_daily_budget_stops_sending_and_resumes_after_24_hours(
    make_worker, fake_meta, monkeypatch
):
    monkeypatch.setattr(settings, "DAILY_LIMIT_SAFETY_MARGIN", 1.0)
    await Database.collection("account_state").update_one(
        {"_id": "primary"}, {"$set": {"messaging_limit": 2}}, upsert=True
    )
    await setup_campaign(3)
    clock = OffsetClock()
    worker = make_worker(clock)

    await drain(worker)

    assert len(fake_meta.calls("messages")) == 2
    assert await states() == ["accepted", "accepted", "deferred"]
    waiting = [r for r in await rows() if r["state"] == "deferred"][0]
    assert waiting["skip_reason"] == "daily_limit"
    assert waiting["attempts"] == 0
    assert as_utc(waiting["next_attempt_at"]) > utcnow() + timedelta(hours=23)

    clock.advance(hours=25)
    await drain(worker)
    assert await states() == ["accepted"] * 3
    assert len(fake_meta.calls("messages")) == 3


@pytest.mark.asyncio
async def test_a_paused_campaign_returns_a_claimed_recipient_to_the_queue(
    make_worker, fake_meta
):
    campaign, _ = await setup_campaign(1)
    claimed = await campaigns.claim_next_recipient()
    await campaigns.pause_campaign(campaign["_id"])

    await make_worker()._process(claimed, utcnow())

    assert await states() == ["queued"]
    assert fake_meta.calls("messages") == []


@pytest.mark.asyncio
async def test_a_cancelled_campaign_cancels_a_claimed_recipient(make_worker, fake_meta):
    campaign, _ = await setup_campaign(1)
    claimed = await campaigns.claim_next_recipient()
    await campaigns.cancel_campaign(campaign["_id"])

    await make_worker()._process(claimed, utcnow())

    assert await states() == ["cancelled"]
    assert fake_meta.calls("messages") == []


# Loop -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_sends_syncs_the_account_and_stops_gracefully(
    make_worker, fake_meta, monkeypatch
):
    monkeypatch.setattr(settings, "WORKER_POLL_INTERVAL_SECONDS", 0.01)
    await setup_campaign(2)
    worker = make_worker(worker_id="loop")
    task = asyncio.create_task(worker.run())

    for _ in range(200):
        if await states() == ["accepted", "accepted"] and fake_meta.calls("phone"):
            break
        await asyncio.sleep(0.01)
    worker.stop()
    await asyncio.wait_for(task, timeout=5)

    assert await states() == ["accepted", "accepted"]
    assert len(fake_meta.calls("phone")) == 1
    state = await Database.collection("account_state").find_one({"_id": "primary"})
    assert state["messaging_limit"] == 250
    lock = await Database.collection(COL_WORKER_LOCKS).find_one({"_id": "campaign_worker"})
    assert as_utc(lock["lease_until"]) <= utcnow()  # released on stop


@pytest.mark.asyncio
async def test_run_survives_an_unexpected_error(make_worker, monkeypatch):
    monkeypatch.setattr(settings, "WORKER_POLL_INTERVAL_SECONDS", 0.01)
    worker = make_worker()
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database hiccup")
        worker.stop()
        return campaign_worker.IDLE

    monkeypatch.setattr(worker, "run_once", flaky)
    await asyncio.wait_for(worker.run(), timeout=5)
    assert len(calls) == 2


def test_module_has_an_entry_point():
    assert callable(campaign_worker.main)
