"""Clock helpers. All stored timestamps are timezone-aware UTC."""
from datetime import datetime, timezone


def utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    """
    Return value as a timezone-aware UTC datetime.

    MongoDB hands datetimes back as naive UTC, so naive values are assumed to
    already be UTC.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
