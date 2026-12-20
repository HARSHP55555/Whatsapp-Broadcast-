"""
Rate limiting for outbound template sends.

Four independent limits, all pure functions of a clock (injectable for tests):

* a global token bucket (messages per second),
* per-recipient pacing (Meta allows one message per 6 s to the same user),
* a daily unique-recipient budget over a moving 24 h, shared by all campaigns,
* a daily send window in the recipient's time zone.

Plus ``backoff_seconds`` for retries (Meta suggests ``4^X`` seconds).
"""
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.config import settings
from app.models.schemas import (
    COL_ACCOUNT_STATE,
    COL_MESSAGES,
    DIRECTION_OUTBOUND,
)
from app.services.database import Database
from app.utils.clock import as_utc, utcnow

Clock = Callable[[], datetime]

_DAY = timedelta(hours=24)
_MAX_BACKOFF_SECONDS = 3600.0


class TokenBucket:
    """A token bucket that refills ``rate_per_second`` tokens per second."""

    def __init__(
        self,
        rate_per_second: float,
        capacity: Optional[float] = None,
        clock: Clock = utcnow,
    ):
        if rate_per_second <= 0:
            raise ValueError("rate_per_second must be positive")
        self.rate = float(rate_per_second)
        self.capacity = float(capacity) if capacity else max(1.0, self.rate)
        self._clock = clock
        self._tokens = self.capacity
        self._updated = clock()

    def _refill(self) -> None:
        now = self._clock()
        elapsed = max(0.0, (now - self._updated).total_seconds())
        self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
        self._updated = now

    def try_acquire(self) -> float:
        """Take one token. Returns 0.0 on success, else the seconds to wait."""
        self._refill()
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return 0.0
        return (1.0 - self._tokens) / self.rate


def backoff_seconds(
    attempt: int,
    base: float = 4.0,
    cap: float = _MAX_BACKOFF_SECONDS,
    rng: Callable[[], float] = random.random,
) -> float:
    """
    Retry delay of ``base ** attempt`` seconds plus up to 50 % random jitter.

    ``attempt`` is the number of attempts already made (1 for the first retry).
    """
    delay = base ** max(attempt, 0)
    return min(delay * (1.0 + 0.5 * rng()), cap)


def recipient_wait_seconds(contact: Dict, now: datetime) -> float:
    """Seconds to wait before this contact may be messaged again (0 if none)."""
    last = contact.get("last_outbound_at")
    if last is None:
        return 0.0
    elapsed = (now - as_utc(last)).total_seconds()
    return max(0.0, settings.PER_RECIPIENT_MIN_INTERVAL_SECONDS - elapsed)


# Send window -----------------------------------------------------------


def _zone(name: Optional[str]):
    """Resolve a time zone name, falling back to the configured default, then UTC."""
    for candidate in (name, settings.SEND_WINDOW_TIMEZONE):
        if not candidate:
            continue
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError, KeyError, TypeError, OSError):
            continue
    return timezone.utc


def _window_hours(
    start_hour: Optional[int], end_hour: Optional[int]
) -> Tuple[int, int]:
    start = settings.SEND_WINDOW_START_HOUR if start_hour is None else start_hour
    end = settings.SEND_WINDOW_END_HOUR if end_hour is None else end_hour
    return start, end


def in_send_window(
    now: datetime,
    tz_name: Optional[str] = None,
    start_hour: Optional[int] = None,
    end_hour: Optional[int] = None,
) -> bool:
    """
    True if ``now`` falls inside the daily window in the given time zone.

    The window is [start_hour, end_hour) in local hours. start > end means the
    window crosses midnight. start == end means no restriction.
    """
    start, end = _window_hours(start_hour, end_hour)
    if start == end:
        return True
    hour = as_utc(now).astimezone(_zone(tz_name)).hour
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def next_window_start(
    now: datetime,
    tz_name: Optional[str] = None,
    start_hour: Optional[int] = None,
    end_hour: Optional[int] = None,
) -> datetime:
    """The first moment (UTC) at or after ``now`` that is inside the window."""
    now = as_utc(now)
    if in_send_window(now, tz_name, start_hour, end_hour):
        return now
    start, _ = _window_hours(start_hour, end_hour)
    local = now.astimezone(_zone(tz_name))
    candidate = local.replace(hour=start, minute=0, second=0, microsecond=0)
    if candidate <= local:
        candidate += timedelta(days=1)
    return candidate.astimezone(timezone.utc)


# Daily unique-recipient budget ----------------------------------------


@dataclass(frozen=True)
class DailyBudget:
    """
    The moving 24 h unique-recipient budget.

    ``limit`` is None when the account limit is unlimited. ``retry_at`` is when
    the first slot frees up (None when nothing is counted).
    """

    limit: Optional[int]
    used: int
    retry_at: Optional[datetime]

    @property
    def remaining(self) -> Optional[int]:
        if self.limit is None:
            return None
        return max(0, self.limit - self.used)


async def daily_limit() -> Optional[int]:
    """
    The usable daily limit: the account limit (``account_state.messaging_limit``)
    or ``DAILY_LIMIT_FALLBACK``, times ``DAILY_LIMIT_SAFETY_MARGIN``.
    Returns None for an unlimited account.
    """
    state = await Database.collection(COL_ACCOUNT_STATE).find_one({"_id": "primary"})
    state = state or {}
    if state.get("messaging_limit_unlimited"):
        return None
    raw = state.get("messaging_limit") or settings.DAILY_LIMIT_FALLBACK
    return max(0, int(raw * settings.DAILY_LIMIT_SAFETY_MARGIN))


async def recipients_in_window(now: datetime) -> Dict[str, datetime]:
    """
    Unique recipients messaged in the last 24 h across all campaigns, mapped to
    their most recent send time. Only outbound docs with ``counts_toward_limit``
    count.
    """
    since = as_utc(now) - _DAY
    cursor = Database.collection(COL_MESSAGES).find(
        {
            "direction": DIRECTION_OUTBOUND,
            "counts_toward_limit": True,
            "sent_at": {"$gte": since},
        },
        {"to": 1, "sent_at": 1},
    )
    latest: Dict[str, datetime] = {}
    async for doc in cursor:
        to = doc.get("to")
        sent_at = doc.get("sent_at")
        if not to or sent_at is None:
            continue
        sent_at = as_utc(sent_at)
        if to not in latest or sent_at > latest[to]:
            latest[to] = sent_at
    return latest


async def get_daily_budget(now: datetime) -> DailyBudget:
    """Current usage of the moving 24 h unique-recipient budget."""
    limit = await daily_limit()
    latest = await recipients_in_window(now)
    retry_at = (min(latest.values()) + _DAY) if latest else None
    return DailyBudget(limit=limit, used=len(latest), retry_at=retry_at)


async def budget_allows(now: datetime, to: str) -> Tuple[bool, DailyBudget]:
    """
    Whether a message to ``to`` (digits-only WhatsApp id) fits the daily budget.

    A recipient already counted in the last 24 h is free, because the limit
    counts unique recipients.
    """
    budget = await get_daily_budget(now)
    if budget.limit is None:
        return True, budget
    latest = await recipients_in_window(now)
    if to in latest:
        return True, budget
    return budget.used < budget.limit, budget


class RateLimiter:
    """Holds the global token bucket and the clock the worker runs on."""

    def __init__(
        self,
        clock: Clock = utcnow,
        rate_per_second: Optional[float] = None,
    ):
        self.clock = clock
        self.bucket = TokenBucket(
            rate_per_second or settings.SEND_RATE_PER_SECOND, clock=clock
        )

    def now(self) -> datetime:
        return self.clock()

    def token_wait(self) -> float:
        """Seconds to wait for a global send token (0.0 means go ahead)."""
        return self.bucket.try_acquire()
