"""
Account state and account-level webhook events.

Keeps one ``account_state`` document (``_id="primary"``) with the messaging
limit, quality rating and the circuit breaker. The circuit breaker pauses all
sending: the campaign worker does nothing while it is open.

Webhook fields handled: ``phone_number_quality_update``,
``business_capability_update``, ``account_update``, ``account_alerts``.
"""
import re
from typing import Any, Dict, Optional, Tuple

from app.config import settings
from app.models.schemas import COL_ACCOUNT_STATE
from app.services.alerts import send_alert
from app.services.database import Database
from app.utils.clock import utcnow
from app.utils.logger import logger

STATE_ID = "primary"
QUALITY_CIRCUIT_REASON = "quality_red"

# account_update events that mean the account cannot send as normal.
_PAUSING_ACCOUNT_EVENTS = frozenset({
    "ACCOUNT_VIOLATION",
    "ACCOUNT_RESTRICTION",
    "DISABLED_UPDATE",
    "ACCOUNT_DELETED",
})

_TIER_RE = re.compile(r"^TIER_(\d+)([KM]?)$")
_LIMIT_KEYS = (
    "max_daily_conversations_per_business",
    "max_daily_conversation_per_phone",
    "current_limit",
)


def parse_limit(value: Any) -> Tuple[Optional[int], bool]:
    """
    Parse a messaging limit into ``(limit, unlimited)``.

    Accepts tier names (``TIER_250``, ``TIER_2K``, ``TIER_UNLIMITED``) and plain
    numbers. ``(None, False)`` means the value is unknown or not set
    (``TIER_NOT_SET``) and must not overwrite a stored limit.
    """
    if value is None or isinstance(value, bool):
        return None, False
    if isinstance(value, (int, float)):
        return (int(value), False) if value > 0 else (None, False)
    text = str(value).strip().upper()
    if text == "TIER_UNLIMITED":
        return None, True
    match = _TIER_RE.match(text)
    if match:
        factor = {"": 1, "K": 1000, "M": 1000000}[match.group(2)]
        return int(match.group(1)) * factor, False
    if text.isdigit() and int(text) > 0:
        return int(text), False
    return None, False


async def get_account_state() -> Dict:
    """The stored account state (an empty dict if nothing is stored yet)."""
    return await Database.collection(COL_ACCOUNT_STATE).find_one({"_id": STATE_ID}) or {}


async def _update_state(fields: Dict[str, Any]) -> None:
    now = utcnow()
    fields = {**fields, "updated_at": now}
    await Database.collection(COL_ACCOUNT_STATE).update_one(
        {"_id": STATE_ID},
        {"$set": fields, "$setOnInsert": {"created_at": now}},
        upsert=True,
    )


async def _store_limit(limit: Optional[int], unlimited: bool, tier: Any) -> None:
    """Store a limit change and warn when it went down."""
    if limit is None and not unlimited:
        return
    state = await get_account_state()
    old = state.get("messaging_limit")
    await _update_state({
        "messaging_limit": limit,
        "messaging_limit_unlimited": unlimited,
        "messaging_limit_tier": str(tier) if tier is not None else None,
    })
    if limit is not None and old is not None and limit < old:
        await send_alert(
            "warning",
            "WhatsApp messaging limit decreased",
            f"Daily limit went from {old} to {limit}.",
        )


# Circuit breaker -------------------------------------------------------


async def is_circuit_open() -> bool:
    """True while sending is paused by the circuit breaker."""
    return bool((await get_account_state()).get("circuit", {}).get("open"))


async def open_circuit(reason: str, code: Optional[int] = None) -> bool:
    """
    Pause all sending. Alerts once per opening.

    Returns True if this call opened the circuit, False if it was already open.
    """
    now = utcnow()
    collection = Database.collection(COL_ACCOUNT_STATE)
    await collection.update_one(
        {"_id": STATE_ID}, {"$setOnInsert": {"created_at": now}}, upsert=True
    )
    previous = await collection.find_one_and_update(
        {"_id": STATE_ID, "circuit.open": {"$ne": True}},
        {"$set": {
            "circuit": {
                "open": True,
                "reason": reason,
                "code": code,
                "opened_at": now,
            },
            "updated_at": now,
        }},
    )
    if previous is None:
        return False
    logger.error("Circuit opened: reason=%s code=%s", reason, code)
    await send_alert(
        "critical",
        "WhatsApp sending paused (circuit open)",
        f"reason={reason} code={code}. Fix the cause, then close the circuit.",
    )
    return True


async def close_circuit(closed_by: str = "operator") -> bool:
    """Resume sending. Returns True if the circuit was open."""
    now = utcnow()
    previous = await Database.collection(COL_ACCOUNT_STATE).find_one_and_update(
        {"_id": STATE_ID, "circuit.open": True},
        {"$set": {
            "circuit": {"open": False, "closed_at": now, "closed_by": closed_by},
            "updated_at": now,
        }},
    )
    if previous is None:
        return False
    logger.info("Circuit closed by %s", closed_by)
    await send_alert("info", "WhatsApp sending resumed (circuit closed)", closed_by)
    return True


# Sync and webhook handlers --------------------------------------------


async def apply_quality(rating: Optional[str]) -> None:
    """
    Store the phone number quality rating.

    RED opens the circuit. A circuit this module opened for RED closes again
    when the rating recovers. Any other circuit needs an operator.
    """
    if not rating:
        return
    rating = str(rating).upper()
    await _update_state({"quality_rating": rating})
    if rating == "RED":
        await open_circuit(QUALITY_CIRCUIT_REASON)
        return
    circuit = (await get_account_state()).get("circuit") or {}
    if circuit.get("open") and circuit.get("reason") == QUALITY_CIRCUIT_REASON:
        await close_circuit("quality_recovered")


async def sync_account_state(whatsapp=None) -> Dict:
    """
    Read the messaging limit and quality rating from Meta and store them.

    Calls ``GET /{phone_number_id}`` once. Errors propagate to the caller.
    """
    if whatsapp is None:
        from app.services.whatsapp import WhatsAppService

        whatsapp = WhatsAppService()
        owned = True
    else:
        owned = False
    try:
        data = await whatsapp.graph_get(
            settings.WHATSAPP_PHONE_NUMBER_ID,
            params={
                "fields": "whatsapp_business_manager_messaging_limit,quality_rating"
            },
        )
    finally:
        if owned:
            await whatsapp.close()
    tier = data.get("whatsapp_business_manager_messaging_limit")
    limit, unlimited = parse_limit(tier)
    await _store_limit(limit, unlimited, tier)
    await apply_quality(data.get("quality_rating"))
    await _update_state({"last_synced_at": utcnow()})
    return await get_account_state()


def _limit_from(value: Dict) -> Tuple[Optional[int], bool, Any]:
    for key in _LIMIT_KEYS:
        if value.get(key) is not None:
            limit, unlimited = parse_limit(value[key])
            if limit is not None or unlimited:
                return limit, unlimited, value[key]
    return None, False, None


async def _handle_limit_event(field: str, value: Dict) -> None:
    limit, unlimited, raw = _limit_from(value)
    await _store_limit(limit, unlimited, raw)
    await _update_state({
        "last_event": {"field": field, "event": value.get("event"), "at": utcnow()}
    })
    logger.info("Account event %s stored: event=%s", field, value.get("event"))


async def _handle_account_update(value: Dict) -> None:
    event = str(value.get("event") or "").upper()
    await _update_state({"last_event": {
        "field": "account_update", "event": event, "at": utcnow()
    }})
    if event in _PAUSING_ACCOUNT_EVENTS:
        await open_circuit(f"account_update:{event}")
    elif event:
        logger.info("account_update event received: %s", event)


async def _handle_account_alert(value: Dict) -> None:
    severity = str(value.get("alert_severity") or "").upper()
    status = str(value.get("alert_status") or "").upper()
    kind = value.get("alert_type")
    await _update_state({"last_alert": {
        "severity": severity,
        "status": status,
        "type": kind,
        "at": utcnow(),
    }})
    if status == "RESOLVED":
        return
    level = "critical" if severity == "CRITICAL" else "warning"
    await send_alert(
        level,
        "WhatsApp account alert",
        f"type={kind} severity={severity} status={status}",
    )


async def handle_account_event(field: str, value: Dict) -> None:
    """Handle an account-level webhook change."""
    value = value if isinstance(value, dict) else {}
    if field in ("phone_number_quality_update", "business_capability_update"):
        await _handle_limit_event(field, value)
    elif field == "account_update":
        await _handle_account_update(value)
    elif field == "account_alerts":
        await _handle_account_alert(value)
    else:
        logger.info("Ignoring account event field: %s", field)
