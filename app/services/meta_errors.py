"""
Meta error classifier
Maps Cloud API error codes to the action the sender must take.

``retryable`` means the same message may be attempted again later (by the
campaign worker). Only ``THROTTLE`` is retried inside the HTTP client, and
``defer_seconds`` is the minimum wait before any later attempt.
"""
from dataclasses import dataclass
from typing import Dict, Optional

THROTTLE = "THROTTLE"
DEFER_24H = "DEFER_24H"
OPT_OUT = "OPT_OUT"
UNDELIVERABLE = "UNDELIVERABLE"
PAUSE_ALL = "PAUSE_ALL"
TEMPLATE_PAUSED = "TEMPLATE_PAUSED"
TEMPLATE_DISABLED = "TEMPLATE_DISABLED"
TEMPLATE_RESYNC = "TEMPLATE_RESYNC"
BUILDER_BUG = "BUILDER_BUG"
WINDOW_CLOSED = "WINDOW_CLOSED"
AUTH = "AUTH"
TRANSIENT = "TRANSIENT"
FATAL = "FATAL"

ALL_KINDS = (
    THROTTLE,
    DEFER_24H,
    OPT_OUT,
    UNDELIVERABLE,
    PAUSE_ALL,
    TEMPLATE_PAUSED,
    TEMPLATE_DISABLED,
    TEMPLATE_RESYNC,
    BUILDER_BUG,
    WINDOW_CLOSED,
    AUTH,
    TRANSIENT,
    FATAL,
)

_DAY_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class MetaErrorClass:
    """What to do about one Meta error."""

    kind: str
    retryable: bool = False
    defer_seconds: int = 0
    suppress: bool = False
    pause_all: bool = False
    alert: bool = False
    resync_templates: bool = False


_BY_CODE: Dict[int, MetaErrorClass] = {
    # Throughput, WABA and pair rate limits: slow down and retry.
    130429: MetaErrorClass(THROTTLE, retryable=True, defer_seconds=2),
    80007: MetaErrorClass(THROTTLE, retryable=True, defer_seconds=60),
    131056: MetaErrorClass(THROTTLE, retryable=True, defer_seconds=6),
    # Outside the 24h window: needs a template.
    131047: MetaErrorClass(WINDOW_CLOSED),
    # Per-user marketing limit: wait at least 24h, never fail forever.
    131049: MetaErrorClass(DEFER_24H, retryable=True, defer_seconds=_DAY_SECONDS),
    # Recipient opted out of marketing: never retry, suppress.
    131050: MetaErrorClass(OPT_OUT, suppress=True),
    # Spam rate limit on this number: pause campaigns.
    131048: MetaErrorClass(PAUSE_ALL, pause_all=True, alert=True),
    # Not a WhatsApp number, ToS not accepted, or old client.
    131026: MetaErrorClass(UNDELIVERABLE),
    # Payment method problem: pause all sending.
    131042: MetaErrorClass(PAUSE_ALL, pause_all=True, alert=True),
    # Template parameter problems: bugs in the payload builder.
    132000: MetaErrorClass(BUILDER_BUG, alert=True),
    132012: MetaErrorClass(BUILDER_BUG, alert=True),
    # Template missing in that language or not approved: resync.
    132001: MetaErrorClass(TEMPLATE_RESYNC, resync_templates=True),
    # Template content violates policy: disable it locally.
    132007: MetaErrorClass(
        TEMPLATE_DISABLED, alert=True, resync_templates=True
    ),
    # Template paused for low quality.
    132015: MetaErrorClass(
        TEMPLATE_PAUSED, alert=True, resync_templates=True
    ),
    # Template permanently disabled.
    132016: MetaErrorClass(
        TEMPLATE_DISABLED, alert=True, resync_templates=True
    ),
    # Token expired or invalid: page an operator, stop all sending.
    190: MetaErrorClass(AUTH, pause_all=True, alert=True),
    # WABA restricted for a policy violation.
    368: MetaErrorClass(PAUSE_ALL, pause_all=True, alert=True),
}

_THROTTLE_HTTP = MetaErrorClass(THROTTLE, retryable=True, defer_seconds=2)
_AUTH_HTTP = _BY_CODE[190]
_TRANSIENT = MetaErrorClass(TRANSIENT, retryable=True)
_FATAL = MetaErrorClass(FATAL)


def classify_meta_error(
    code: Optional[int],
    http_status: Optional[int] = None,
    subcode: Optional[int] = None,
) -> MetaErrorClass:
    """
    Classify a Meta error by its ``code``, falling back to the HTTP status.

    ``subcode`` is accepted for callers that have it; no current rule depends
    on it (all 190 subcodes mean the token cannot be used).
    """
    try:
        known = _BY_CODE.get(int(code)) if code is not None else None
    except (TypeError, ValueError):
        known = None
    if known is not None:
        return known
    if http_status == 429:
        return _THROTTLE_HTTP
    if http_status == 401:
        return _AUTH_HTTP
    if http_status is not None and http_status >= 500:
        return _TRANSIENT
    return _FATAL
