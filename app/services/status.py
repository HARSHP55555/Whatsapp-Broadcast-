"""
Status tracking

Applies message status webhooks (sent, delivered, read, failed) to outbound
messages and campaign recipients. Updates are idempotent: a replayed webhook
changes nothing, and an older status delivered late never overwrites a newer
one (see app.models.states).
"""
from datetime import timedelta
from typing import Any, Dict, List, Optional

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.models.schemas import (
    COL_ACCOUNT_STATE,
    COL_CAMPAIGN_RECIPIENTS,
    COL_CONTACTS,
    COL_MESSAGES,
    OPT_OUT_SCOPE_ALL,
    OPT_OUT_SCOPE_MARKETING,
)
from app.models.states import (
    MSG_ACCEPTED,
    MSG_DELIVERED,
    MSG_FAILED,
    MSG_READ,
    MSG_SENT,
    RS_ACCEPTED,
    RS_DELIVERED,
    RS_FAILED,
    RS_READ,
    RS_SENT,
    can_transition,
)
from app.services.alerts import send_alert
from app.services.contacts import find_contact, get_contact
from app.services.database import Database
from app.services.meta_errors import DEFER_24H, UNDELIVERABLE, classify_meta_error
from app.services.suppression import set_marketing_block, suppress_contact
from app.utils.clock import utcnow
from app.utils.logger import logger

UNDELIVERABLE_SUPPRESS_THRESHOLD = 3

_STATE_FOR_STATUS = {
    MSG_ACCEPTED: RS_ACCEPTED,
    MSG_SENT: RS_SENT,
    MSG_DELIVERED: RS_DELIVERED,
    MSG_READ: RS_READ,
    MSG_FAILED: RS_FAILED,
}
_PRICING_KEYS = ("billable", "pricing_model", "category", "type")
_RACE_RETRIES = 3


def _clean_errors(raw: Any) -> List[Dict]:
    errors = []
    for error in raw or []:
        if not isinstance(error, dict):
            continue
        errors.append({
            "code": error.get("code"),
            "title": error.get("title"),
            "message": error.get("message"),
            "details": (error.get("error_data") or {}).get("details"),
        })
    return errors


def _clean_pricing(raw: Any) -> Optional[Dict]:
    if not isinstance(raw, dict):
        return None
    pricing = {k: raw[k] for k in _PRICING_KEYS if k in raw}
    return pricing or None


def _split_opaque(opaque: Optional[str]):
    campaign_id, _, recipient_id = (opaque or "").partition(":")
    if not campaign_id or not recipient_id:
        return None, None
    return campaign_id, recipient_id


def _recipient_key(recipient_id: str) -> Any:
    try:
        return ObjectId(recipient_id)
    except Exception:
        return recipient_id


async def _attach_wamid_to_message(opaque: str, wamid: str) -> Optional[Dict]:
    """A status can arrive before the send call stored the wamid."""
    return await Database.collection(COL_MESSAGES).find_one_and_update(
        {"client_ref": opaque, "$or": [{"wamid": {"$exists": False}}, {"wamid": None}]},
        {"$set": {"wamid": wamid, "updated_at": utcnow()}},
        return_document=ReturnDocument.AFTER,
    )


async def _find_recipient(
    wamid: str, opaque: Optional[str], doc: Optional[Dict]
) -> Optional[Dict]:
    """Find the campaign recipient by wamid, else by the opaque callback data."""
    recipients = Database.collection(COL_CAMPAIGN_RECIPIENTS)
    found = await recipients.find_one({"wamid": wamid})
    if found is not None:
        return found
    if not opaque and doc and doc.get("campaign_id") and doc.get("recipient_id"):
        opaque = f"{doc['campaign_id']}:{doc['recipient_id']}"
    campaign_id, recipient_id = _split_opaque(opaque)
    if campaign_id is None:
        return None
    found = await recipients.find_one({"_id": _recipient_key(recipient_id)})
    if found is None or str(found.get("campaign_id")) != campaign_id:
        return None
    if found.get("wamid") and found["wamid"] != wamid:
        return None  # an earlier attempt's wamid: this status is not for this row
    if not found.get("wamid"):
        await recipients.update_one(
            {"_id": found["_id"]}, {"$set": {"wamid": wamid}}
        )
        found = {**found, "wamid": wamid}
    return found


def _is_replay(doc: Dict, status_type: str, timestamp: Any) -> bool:
    return any(
        entry.get("status") == status_type and entry.get("timestamp") == timestamp
        for entry in doc.get("status_history") or []
    )


async def _apply_to_recipient(
    recipient: Dict, status_type: str, timestamp: Any, errors: List[Dict]
) -> bool:
    """Move the recipient along the state machine. True when its state changed."""
    target = _STATE_FOR_STATUS.get(status_type)
    if target is None:
        return False
    recipients = Database.collection(COL_CAMPAIGN_RECIPIENTS)
    for _ in range(_RACE_RETRIES):
        current = recipient.get("state")
        if not can_transition(current, target):
            return False
        changes: Dict[str, Any] = {
            "state": target,
            "updated_at": utcnow(),
            f"timestamps.{status_type}": timestamp,
        }
        if target == RS_FAILED:
            first = errors[0] if errors else {}
            changes["error"] = {
                "code": first.get("code"),
                "title": first.get("title"),
                "details": first.get("details") or first.get("message"),
                "kind": classify_meta_error(first.get("code")).kind,
            }
        result = await recipients.update_one(
            {"_id": recipient["_id"], "state": current}, {"$set": changes}
        )
        if result.matched_count:
            return True
        recipient = await recipients.find_one({"_id": recipient["_id"]}) or recipient
    return False


async def _resolve_contact(
    recipient: Optional[Dict], doc: Optional[Dict], status: Dict
) -> Optional[Dict]:
    if recipient and recipient.get("contact_id"):
        contact = await get_contact(recipient["contact_id"])
        if contact:
            return contact
    digits = status.get("recipient_id") or ""
    phone = (doc or {}).get("to") or digits
    phone = ("+" + str(phone).lstrip("+")) if phone else None
    return await find_contact(phone, status.get("recipient_user_id"))


async def _open_circuit(code: Optional[int]) -> None:
    state = Database.collection(COL_ACCOUNT_STATE)
    circuit = {
        "open": True,
        "reason": "meta_error_in_status",
        "code": code,
        "opened_at": utcnow(),
    }
    try:
        await state.update_one(
            {"_id": "primary", "circuit.open": {"$ne": True}},
            {"$set": {"circuit": circuit}},
            upsert=True,
        )
    except DuplicateKeyError:
        pass  # already open


async def _handle_failure(
    recipient: Optional[Dict], doc: Optional[Dict], status: Dict, errors: List[Dict]
) -> None:
    """Apply the Meta error classifier to a failed status."""
    code = errors[0].get("code") if errors else None
    action = classify_meta_error(code)
    contact = await _resolve_contact(recipient, doc, status)
    if contact is not None:
        if action.suppress:
            await suppress_contact(
                contact["_id"],
                reason=f"meta_error_{code}",
                scope=OPT_OUT_SCOPE_MARKETING,
                source="status_webhook",
            )
        if action.kind == DEFER_24H:
            await set_marketing_block(
                contact["_id"], utcnow() + timedelta(seconds=action.defer_seconds)
            )
        if action.kind == UNDELIVERABLE:
            updated = await Database.collection(COL_CONTACTS).find_one_and_update(
                {"_id": contact["_id"]},
                {"$inc": {"undeliverable_count": 1}},
                return_document=ReturnDocument.AFTER,
            )
            if (
                updated
                and updated.get("undeliverable_count", 0) >= UNDELIVERABLE_SUPPRESS_THRESHOLD
                and not updated.get("suppressed")
            ):
                await suppress_contact(
                    contact["_id"],
                    reason=f"meta_error_{code}_repeated",
                    scope=OPT_OUT_SCOPE_ALL,
                    source="status_webhook",
                )
    if action.pause_all:
        await _open_circuit(code)
    if action.alert:
        title = errors[0].get("title") if errors else ""
        await send_alert(
            "error",
            f"Meta error {code} reported in a message status",
            f"kind={action.kind} title={title}",
        )


async def process_status(status: Dict) -> None:
    """
    Apply one status webhook entry.

    Looks the message up by wamid. If the send call has not stored the wamid
    yet, the opaque callback data ("<campaign_id>:<recipient_id>") ties the
    status to its message and recipient. Replays are ignored, a lower-ranked
    status never overwrites a higher one, and "failed" never overwrites
    "delivered" or "read". Errors are classified only when a message newly
    becomes failed.
    """
    wamid = status.get("id")
    status_type = status.get("status")
    if not wamid or not status_type:
        logger.warning("Ignoring status without an id or status")
        return
    timestamp = status.get("timestamp")
    errors = _clean_errors(status.get("errors"))
    pricing = _clean_pricing(status.get("pricing"))
    opaque = status.get("biz_opaque_callback_data")

    doc = await Database.collection(COL_MESSAGES).find_one({"wamid": wamid})
    if doc is None and opaque:
        doc = await _attach_wamid_to_message(opaque, wamid)
    recipient = await _find_recipient(wamid, opaque, doc)
    if doc is None and recipient is None:
        logger.debug("Status %s for a message that is not tracked", status_type)
        return
    if doc is not None and _is_replay(doc, status_type, timestamp):
        logger.debug("Ignoring replayed %s status", status_type)
        return

    became_failed = False
    if doc is not None:
        previous = doc.get("status")
        stored = await Database().update_message_status_by_wamid(
            wamid, status_type, timestamp, errors or None, pricing
        )
        became_failed = (
            status_type == MSG_FAILED and stored == MSG_FAILED and previous != MSG_FAILED
        )
    if recipient is not None:
        moved = await _apply_to_recipient(recipient, status_type, timestamp, errors)
        if doc is None:
            became_failed = status_type == MSG_FAILED and moved
    if became_failed:
        await _handle_failure(recipient, doc, status, errors)
    logger.info("Status %s applied", status_type)
