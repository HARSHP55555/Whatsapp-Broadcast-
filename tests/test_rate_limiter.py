"""Rate limiter with an injected clock (no real waiting)."""
from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.models.schemas import COL_ACCOUNT_STATE, COL_MESSAGES
from app.services import rate_limiter
from app.services.database import Database

T0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, start=T0):
        self.value = start

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


def test_token_bucket_allows_a_burst_then_paces():
    clock = FakeClock()
    bucket = rate_limiter.TokenBucket(2, capacity=2, clock=clock)
    assert bucket.try_acquire() == 0.0
    assert bucket.try_acquire() == 0.0
    wait = bucket.try_acquire()
    assert wait == pytest.approx(0.5)
    clock.advance(0.5)
    assert bucket.try_acquire() == 0.0
    assert bucket.try_acquire() > 0


def test_token_bucket_never_exceeds_capacity():
    clock = FakeClock()
    bucket = rate_limiter.TokenBucket(5, capacity=3, clock=clock)
    clock.advance(3600)
    taken = sum(1 for _ in range(10) if bucket.try_acquire() == 0.0)
    assert taken == 3


def test_token_bucket_rejects_a_non_positive_rate():
    with pytest.raises(ValueError):
        rate_limiter.TokenBucket(0)


def test_rate_limiter_uses_the_configured_rate(monkeypatch):
    monkeypatch.setattr(settings, "SEND_RATE_PER_SECOND", 1)
    clock = FakeClock()
    limiter = rate_limiter.RateLimiter(clock=clock)
    assert limiter.token_wait() == 0.0
    assert limiter.token_wait() == pytest.approx(1.0)
    assert limiter.now() == T0


def test_backoff_is_four_to_the_power_of_attempts_with_jitter():
    assert rate_limiter.backoff_seconds(1, rng=lambda: 0.0) == 4
    assert rate_limiter.backoff_seconds(2, rng=lambda: 0.0) == 16
    assert rate_limiter.backoff_seconds(3, rng=lambda: 1.0) == pytest.approx(96)
    assert rate_limiter.backoff_seconds(20, rng=lambda: 1.0) == 3600
    samples = {rate_limiter.backoff_seconds(2) for _ in range(20)}
    assert len(samples) > 1
    assert all(16 <= value <= 24 for value in samples)


def test_per_recipient_pacing_is_six_seconds():
    assert settings.PER_RECIPIENT_MIN_INTERVAL_SECONDS == 6
    assert rate_limiter.recipient_wait_seconds({}, T0) == 0.0
    contact = {"last_outbound_at": T0 - timedelta(seconds=2)}
    assert rate_limiter.recipient_wait_seconds(contact, T0) == pytest.approx(4)
    contact = {"last_outbound_at": T0 - timedelta(seconds=6)}
    assert rate_limiter.recipient_wait_seconds(contact, T0) == 0.0
    naive = {"last_outbound_at": (T0 - timedelta(seconds=1)).replace(tzinfo=None)}
    assert rate_limiter.recipient_wait_seconds(naive, T0) == pytest.approx(5)


# Send window ----------------------------------------------------------


def utc(hour, minute=0, day=1):
    return datetime(2026, 6, day, hour, minute, tzinfo=timezone.utc)


def test_send_window_is_judged_in_the_recipient_time_zone():
    # 09:00 to 21:00. 12:00 UTC is 17:30 in Kolkata and 08:00 in New York.
    assert rate_limiter.in_send_window(utc(12), "Asia/Kolkata")
    assert not rate_limiter.in_send_window(utc(12), "America/New_York")
    assert rate_limiter.in_send_window(utc(13), "America/New_York")


def test_send_window_edges():
    # 03:30 UTC is 09:00 in Kolkata.
    assert rate_limiter.in_send_window(utc(3, 30), "Asia/Kolkata")
    assert not rate_limiter.in_send_window(utc(3, 29), "Asia/Kolkata")
    # 15:30 UTC is 21:00 in Kolkata, which is outside.
    assert not rate_limiter.in_send_window(utc(15, 30), "Asia/Kolkata")
    assert rate_limiter.in_send_window(utc(15, 29), "Asia/Kolkata")


def test_unknown_time_zone_falls_back_to_the_default(monkeypatch):
    monkeypatch.setattr(settings, "SEND_WINDOW_TIMEZONE", "Asia/Kolkata")
    assert rate_limiter.in_send_window(utc(12), "Nowhere/Land")
    assert rate_limiter.in_send_window(utc(12), None)


def test_next_window_start_waits_for_the_morning():
    # 16:00 UTC is 21:30 in Kolkata: next start is 09:00 IST next day = 03:30 UTC.
    start = rate_limiter.next_window_start(utc(16), "Asia/Kolkata")
    assert start == utc(3, 30, day=2)
    # 01:00 UTC is 06:30 IST: same day 03:30 UTC.
    assert rate_limiter.next_window_start(utc(1), "Asia/Kolkata") == utc(3, 30)
    # Inside the window the answer is now.
    assert rate_limiter.next_window_start(utc(12), "Asia/Kolkata") == utc(12)


def test_overnight_and_unrestricted_windows():
    assert rate_limiter.in_send_window(utc(23), "UTC", start_hour=22, end_hour=6)
    assert rate_limiter.in_send_window(utc(5), "UTC", start_hour=22, end_hour=6)
    assert not rate_limiter.in_send_window(utc(12), "UTC", start_hour=22, end_hour=6)
    assert rate_limiter.next_window_start(
        utc(12), "UTC", start_hour=22, end_hour=6
    ) == utc(22)
    assert rate_limiter.in_send_window(utc(3), "UTC", start_hour=0, end_hour=0)


# Daily budget ---------------------------------------------------------


async def add_outbound(to, sent_at, counts=True):
    await Database.collection(COL_MESSAGES).insert_one({
        "direction": "outbound",
        "to": to,
        "sent_at": sent_at,
        "counts_toward_limit": counts,
    })


async def set_limit(**fields):
    await Database.collection(COL_ACCOUNT_STATE).update_one(
        {"_id": "primary"}, {"$set": fields}, upsert=True
    )


@pytest.mark.asyncio
async def test_daily_limit_defaults_to_the_fallback_with_margin(monkeypatch):
    monkeypatch.setattr(settings, "DAILY_LIMIT_FALLBACK", 250)
    monkeypatch.setattr(settings, "DAILY_LIMIT_SAFETY_MARGIN", 0.8)
    assert await rate_limiter.daily_limit() == 200


@pytest.mark.asyncio
async def test_daily_limit_uses_the_account_limit(monkeypatch):
    monkeypatch.setattr(settings, "DAILY_LIMIT_SAFETY_MARGIN", 0.5)
    await set_limit(messaging_limit=1000)
    assert await rate_limiter.daily_limit() == 500


@pytest.mark.asyncio
async def test_unlimited_accounts_have_no_budget_cap():
    await set_limit(messaging_limit=None, messaging_limit_unlimited=True)
    assert await rate_limiter.daily_limit() is None
    allowed, budget = await rate_limiter.budget_allows(T0, "919876543210")
    assert allowed and budget.remaining is None


@pytest.mark.asyncio
async def test_budget_counts_unique_recipients_in_a_moving_24h_window(monkeypatch):
    monkeypatch.setattr(settings, "DAILY_LIMIT_SAFETY_MARGIN", 1.0)
    await set_limit(messaging_limit=3)
    await add_outbound("111", T0 - timedelta(hours=23))
    await add_outbound("111", T0 - timedelta(hours=1))  # same person: counted once
    await add_outbound("222", T0 - timedelta(hours=2))
    await add_outbound("333", T0 - timedelta(hours=25))  # outside the window
    await add_outbound("444", T0 - timedelta(hours=1), counts=False)  # not counted

    budget = await rate_limiter.get_daily_budget(T0)
    assert (budget.limit, budget.used, budget.remaining) == (3, 2, 1)

    allowed, _ = await rate_limiter.budget_allows(T0, "555")
    assert allowed
    await add_outbound("555", T0)
    allowed, budget = await rate_limiter.budget_allows(T0, "666")
    assert not allowed
    assert budget.used == 3
    # A recipient already counted is free even when the budget is full.
    allowed, _ = await rate_limiter.budget_allows(T0, "111")
    assert allowed


@pytest.mark.asyncio
async def test_budget_frees_up_as_the_window_moves(monkeypatch):
    monkeypatch.setattr(settings, "DAILY_LIMIT_SAFETY_MARGIN", 1.0)
    await set_limit(messaging_limit=2)
    await add_outbound("111", T0 - timedelta(hours=10))
    await add_outbound("222", T0 - timedelta(hours=2))

    allowed, budget = await rate_limiter.budget_allows(T0, "333")
    assert not allowed
    # The oldest recipient leaves the window 14 hours from now.
    assert budget.retry_at == T0 + timedelta(hours=14)

    later = T0 + timedelta(hours=14, seconds=1)
    allowed, budget = await rate_limiter.budget_allows(later, "333")
    assert allowed
    assert budget.used == 1


@pytest.mark.asyncio
async def test_budget_is_shared_across_campaigns(monkeypatch):
    monkeypatch.setattr(settings, "DAILY_LIMIT_SAFETY_MARGIN", 1.0)
    await set_limit(messaging_limit=2)
    for campaign, to in (("c1", "111"), ("c2", "222")):
        await Database.collection(COL_MESSAGES).insert_one({
            "direction": "outbound", "to": to, "campaign_id": campaign,
            "sent_at": T0, "counts_toward_limit": True,
        })
    allowed, _ = await rate_limiter.budget_allows(T0, "333")
    assert not allowed
