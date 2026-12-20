"""
Campaigns and the recipient outbox.

A campaign sends one template to an audience of contacts. Each contact becomes
one ``campaign_recipients`` row (unique per ``(campaign_id, contact_id)``, so
enqueueing twice is harmless). The worker claims rows atomically with a lease.

Crash rules, enforced by ``recover_stale_leases``:

* A ``sending`` row whose lease expired and has no ``send_started_at`` was
  never sent. It goes back to ``queued``.
* One with ``send_started_at`` may have been sent. It becomes ``unknown`` and is
  never resent automatically. A status webhook carrying the opaque data
  ``"<campaign_id>:<recipient_id>"`` resolves it (``reconcile_unknown``).

``campaign_id`` is stored on recipient and message documents as a string.
"""
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.models.schemas import (
    CATEGORY_MARKETING,
    COL_CAMPAIGN_RECIPIENTS,
    COL_CAMPAIGNS,
    COL_CONTACTS,
    COL_MESSAGES,
    COL_TEMPLATES,
    OPT_IN_OPTED_IN,
)
from app.models.states import (
    MSG_ACCEPTED,
    MSG_DELIVERED,
    MSG_FAILED,
    MSG_READ,
    MSG_SENT,
    RS_ACCEPTED,
    RS_CANCELLED,
    RS_DEFERRED,
    RS_QUEUED,
    RS_SENDING,
    RS_SKIPPED,
    RS_UNKNOWN,
    can_transition,
)
from app.services import outbound, rate_limiter
from app.services.alerts import send_alert
from app.services.database import Database
from app.utils.clock import as_utc, utcnow
from app.utils.logger import logger
from app.utils.phone import normalize_e164, to_wa_id

CAMPAIGN_DRAFT = "draft"
CAMPAIGN_SCHEDULED = "scheduled"
CAMPAIGN_RUNNING = "running"
CAMPAIGN_PAUSED = "paused"
CAMPAIGN_DONE = "done"
CAMPAIGN_CANCELLED = "cancelled"

_OPEN_STATES = (RS_QUEUED, RS_DEFERRED, RS_SENDING)
# Not in the shared state table: eligibility is only known after the claim, and
# nothing has been sent at that point.
_EXTRA_TRANSITIONS = {(RS_SENDING, RS_SKIPPED)}
_FORBIDDEN_FILTER_OPERATORS = frozenset({"$where", "$function", "$accumulator", "$expr"})
_STATUS_TO_STATE = {
    MSG_ACCEPTED: "accepted",
    MSG_SENT: "sent",
    MSG_DELIVERED: "delivered",
    MSG_READ: "read",
    MSG_FAILED: "failed",
}


def _key(value: Any) -> Any:
    """Ids are ObjectIds, but callers may pass their string form."""
    if isinstance(value, str):
        try:
            return ObjectId(value)
        except (InvalidId, TypeError):
            return value
    return value


def _campaigns():
    return Database.collection(COL_CAMPAIGNS)


def _recipients():
    return Database.collection(COL_CAMPAIGN_RECIPIENTS)


def _validate_filter(value: Any) -> None:
    """Reject operators that run server-side code in an audience filter."""
    if isinstance(value, dict):
        for key, inner in value.items():
            if key in _FORBIDDEN_FILTER_OPERATORS:
                raise ValueError(f"Audience filter operator {key} is not allowed")
            _validate_filter(inner)
    elif isinstance(value, list):
        for inner in value:
            _validate_filter(inner)


# Parameters ------------------------------------------------------------


def _lookup(contact: Dict, path: str) -> Any:
    current: Any = contact
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _resolve(spec: Any, contact: Dict) -> Any:
    if isinstance(spec, str) and spec.startswith("$"):
        value = _lookup(contact, spec[1:])
        return None if value is None else str(value)
    if isinstance(spec, dict):
        return {key: _resolve(inner, contact) for key, inner in spec.items()}
    if isinstance(spec, list):
        return [_resolve(inner, contact) for inner in spec]
    return spec


def resolve_params(param_map: Optional[Dict], contact: Dict) -> Dict:
    """
    Fill a campaign ``param_map`` from a contact.

    The map has the shape of the template ``params`` (see ``outbound``). A
    string starting with ``$`` is a contact field path (``"$name"``,
    ``"$attributes.city"``); any other value is used as is. A missing field
    becomes None, which the send gate rejects as an empty parameter.
    """
    return _resolve(param_map or {}, contact)


# Templates -------------------------------------------------------------


async def find_template(name: str, language: str) -> Optional[Dict]:
    """The stored template for ``(name, language)``, if any."""
    return await Database.collection(COL_TEMPLATES).find_one(
        {"name": name, "language": language}
    )


async def resolve_template(
    name: str, contact_language: Optional[str], default_language: str
) -> Optional[Dict]:
    """The contact's language variant if it exists, else the campaign default."""
    if contact_language and contact_language != default_language:
        variant = await find_template(name, contact_language)
        if variant is not None:
            return variant
    return await find_template(name, default_language)


# Campaign lifecycle ----------------------------------------------------


async def create_campaign(
    name: str,
    template_name: str,
    default_language: Optional[str] = None,
    schedule_at: Optional[datetime] = None,
    param_map: Optional[Dict] = None,
    audience: Optional[Dict] = None,
    created_by: str = "",
) -> Dict:
    """
    Create a draft campaign and return it.

    ``audience`` is a MongoDB filter on ``contacts`` (default: every contact
    that opted in). ``param_map`` is described in ``resolve_params``.
    """
    _validate_filter(audience or {})
    now = utcnow()
    campaign = {
        "name": name,
        "template_name": template_name,
        "default_language": default_language or settings.DEFAULT_TEMPLATE_LANGUAGE,
        "schedule_at": as_utc(schedule_at) if schedule_at else None,
        "param_map": param_map or {},
        "audience": audience or {},
        "status": CAMPAIGN_DRAFT,
        "created_by": created_by,
        "created_at": now,
        "updated_at": now,
    }
    result = await _campaigns().insert_one(campaign)
    campaign["_id"] = result.inserted_id
    return campaign


async def get_campaign(campaign_id: Any) -> Optional[Dict]:
    return await _campaigns().find_one({"_id": _key(campaign_id)})


async def _require_campaign(campaign_id: Any) -> Dict:
    campaign = await get_campaign(campaign_id)
    if campaign is None:
        raise ValueError("Campaign not found")
    return campaign


async def _set_campaign_status(campaign_id: Any, status: str) -> None:
    await _campaigns().update_one(
        {"_id": _key(campaign_id)},
        {"$set": {"status": status, "updated_at": utcnow()}},
    )


async def start_campaign(campaign_id: Any, now: Optional[datetime] = None) -> str:
    """
    Start or resume a campaign. Returns its new status: ``running``, or
    ``scheduled`` when ``schedule_at`` is in the future.
    """
    now = as_utc(now or utcnow())
    campaign = await _require_campaign(campaign_id)
    if campaign["status"] not in (CAMPAIGN_DRAFT, CAMPAIGN_PAUSED, CAMPAIGN_SCHEDULED):
        raise ValueError(f"Cannot start a {campaign['status']} campaign")
    schedule_at = campaign.get("schedule_at")
    status = (
        CAMPAIGN_SCHEDULED
        if schedule_at is not None and as_utc(schedule_at) > now
        else CAMPAIGN_RUNNING
    )
    await _set_campaign_status(campaign_id, status)
    return status


async def pause_campaign(campaign_id: Any) -> None:
    """Stop claiming recipients. Resume with ``start_campaign``."""
    campaign = await _require_campaign(campaign_id)
    if campaign["status"] not in (CAMPAIGN_RUNNING, CAMPAIGN_SCHEDULED):
        raise ValueError(f"Cannot pause a {campaign['status']} campaign")
    await _set_campaign_status(campaign_id, CAMPAIGN_PAUSED)


async def cancel_campaign(campaign_id: Any) -> int:
    """
    Cancel a campaign and every recipient that has not been claimed.
    Returns the number of recipients cancelled.
    """
    campaign = await _require_campaign(campaign_id)
    if campaign["status"] in (CAMPAIGN_DONE, CAMPAIGN_CANCELLED):
        raise ValueError(f"Cannot cancel a {campaign['status']} campaign")
    await _set_campaign_status(campaign_id, CAMPAIGN_CANCELLED)
    result = await _recipients().update_many(
        {"campaign_id": str(campaign["_id"]),
         "state": {"$in": [RS_QUEUED, RS_DEFERRED]}},
        {"$set": {"state": RS_CANCELLED, "next_attempt_at": None,
                  "updated_at": utcnow()}},
    )
    return result.modified_count


async def finalize_campaigns() -> int:
    """Mark running campaigns with no open recipients as done."""
    finished = 0
    async for campaign in _campaigns().find({"status": CAMPAIGN_RUNNING}, {"_id": 1}):
        open_rows = await _recipients().count_documents({
            "campaign_id": str(campaign["_id"]), "state": {"$in": list(_OPEN_STATES)}
        })
        if open_rows == 0:
            await _campaigns().update_one(
                {"_id": campaign["_id"], "status": CAMPAIGN_RUNNING},
                {"$set": {"status": CAMPAIGN_DONE, "updated_at": utcnow()}},
            )
            finished += 1
    return finished


# Audience --------------------------------------------------------------


def _audience_filter(campaign: Dict, contact_filter: Optional[Dict]) -> Dict:
    query = contact_filter if contact_filter is not None else campaign.get("audience")
    query = query or {"opt_in.status": OPT_IN_OPTED_IN}
    _validate_filter(query)
    return query


async def enqueue_audience(
    campaign_id: Any, contact_filter: Optional[Dict] = None
) -> Dict[str, int]:
    """
    Add one queued recipient per matching contact. Idempotent: contacts that
    already have a row are counted as ``existing``. Parameters are resolved
    now from the contact, so later edits to a contact do not change the send.
    """
    campaign = await _require_campaign(campaign_id)
    query = _audience_filter(campaign, contact_filter)
    cid = str(campaign["_id"])
    now = utcnow()
    added = existing = 0
    async for contact in Database.collection(COL_CONTACTS).find(query):
        row = {
            "campaign_id": cid,
            "contact_id": contact["_id"],
            "phone_e164": contact.get("phone_e164"),
            "params": resolve_params(campaign.get("param_map"), contact),
            "state": RS_QUEUED,
            "skip_reason": None,
            "attempts": 0,
            "next_attempt_at": None,
            "lease_until": None,
            "claim_token": None,
            "send_started_at": None,
            "wamid": None,
            "error": None,
            "created_at": now,
            "updated_at": now,
        }
        try:
            await _recipients().insert_one(row)
            added += 1
        except DuplicateKeyError:
            existing += 1
    return {"added": added, "existing": existing}


async def dry_run(campaign_id: Any, now: Optional[datetime] = None) -> Dict:
    """
    Evaluate a campaign without sending or calling Meta.

    Returns the audience size, how many contacts pass the send gate, the skip
    reasons, and whether the new recipients fit the daily budget.
    """
    now = as_utc(now or utcnow())
    campaign = await _require_campaign(campaign_id)
    query = _audience_filter(campaign, None)
    default_language = campaign["default_language"]
    skipped: Dict[str, int] = {}
    eligible_numbers = set()
    total = eligible = 0
    async for contact in Database.collection(COL_CONTACTS).find(query):
        total += 1
        template = await resolve_template(
            campaign["template_name"], contact.get("language"), default_language
        )
        params = resolve_params(campaign.get("param_map"), contact)
        ok, reason = outbound.check_eligibility(contact, template, now, params)
        if not ok:
            key = reason.split(":")[0]
            skipped[key] = skipped.get(key, 0) + 1
            continue
        eligible += 1
        eligible_numbers.add(to_wa_id(normalize_e164(contact["phone_e164"])))
    budget = await rate_limiter.get_daily_budget(now)
    counted = await rate_limiter.recipients_in_window(now)
    new_recipients = len(eligible_numbers - set(counted))
    fits = budget.limit is None or new_recipients <= (budget.remaining or 0)
    return {
        "campaign_id": str(campaign["_id"]),
        "total": total,
        "eligible": eligible,
        "skipped": skipped,
        "new_unique_recipients": new_recipients,
        "daily_limit": budget.limit,
        "daily_used": budget.used,
        "daily_remaining": budget.remaining,
        "fits_daily_budget": fits,
    }


# Claiming and recovery -------------------------------------------------


async def promote_due_deferred(now: datetime) -> int:
    """Move deferred recipients whose wait is over back to the queue."""
    result = await _recipients().update_many(
        {"state": RS_DEFERRED, "next_attempt_at": {"$lte": now}},
        {"$set": {"state": RS_QUEUED, "updated_at": now}},
    )
    return result.modified_count


async def _runnable_campaign_ids(now: datetime) -> List[str]:
    ids: List[str] = []
    async for campaign in _campaigns().find({"status": {"$in": [
        CAMPAIGN_RUNNING, CAMPAIGN_SCHEDULED,
    ]}}):
        if campaign["status"] == CAMPAIGN_SCHEDULED:
            due = campaign.get("schedule_at")
            if due is not None and as_utc(due) > now:
                continue
            await _set_campaign_status(campaign["_id"], CAMPAIGN_RUNNING)
        ids.append(str(campaign["_id"]))
    return ids


async def claim_next_recipient(
    now: Optional[datetime] = None, lease_seconds: Optional[int] = None
) -> Optional[Dict]:
    """
    Atomically claim the next queued recipient of a running campaign.

    The row becomes ``sending`` with a lease and a fresh ``claim_token``. Only
    the holder of the token may update it. Two callers never get the same row.
    """
    now = as_utc(now or utcnow())
    await promote_due_deferred(now)
    campaign_ids = await _runnable_campaign_ids(now)
    if not campaign_ids:
        return None
    lease = lease_seconds if lease_seconds is not None else settings.SENDING_LEASE_SECONDS
    return await _recipients().find_one_and_update(
        {
            "campaign_id": {"$in": campaign_ids},
            "state": RS_QUEUED,
            "$or": [{"next_attempt_at": None}, {"next_attempt_at": {"$lte": now}}],
        },
        {"$set": {
            "state": RS_SENDING,
            "claim_token": uuid.uuid4().hex,
            "lease_until": now + timedelta(seconds=lease),
            "claimed_at": now,
            "updated_at": now,
        }},
        sort=[("created_at", 1), ("_id", 1)],
        return_document=ReturnDocument.AFTER,
    )


async def mark_send_started(
    recipient: Dict, now: Optional[datetime] = None
) -> bool:
    """
    Stamp ``send_started_at`` just before the HTTP call and extend the lease.

    Returns False if the caller no longer holds the claim (the lease was
    recovered meanwhile). The caller must then not send.
    """
    now = as_utc(now or utcnow())
    updated = await _recipients().find_one_and_update(
        {"_id": recipient["_id"], "claim_token": recipient["claim_token"],
         "state": RS_SENDING},
        {
            "$set": {
                "send_started_at": now,
                "lease_until": now + timedelta(seconds=settings.SENDING_LEASE_SECONDS),
                "updated_at": now,
            },
            "$inc": {"attempts": 1},
        },
        return_document=ReturnDocument.AFTER,
    )
    if updated is not None:
        recipient["attempts"] = updated["attempts"]
        recipient["send_started_at"] = now
    return updated is not None


async def _finish(
    recipient: Dict, state: str, now: Optional[datetime] = None, **fields: Any
) -> bool:
    """
    Move a claimed recipient to ``state`` and release the claim.

    The update only applies while the caller still holds the claim, so a row
    that was recovered or resolved by a webhook meanwhile is left alone.
    """
    if not (
        can_transition(RS_SENDING, state)
        or (RS_SENDING, state) in _EXTRA_TRANSITIONS
    ):
        raise ValueError(f"Invalid recipient transition sending -> {state}")
    now = as_utc(now or utcnow())
    values = {
        "state": state,
        "claim_token": None,
        "lease_until": None,
        "next_attempt_at": None,
        "send_started_at": None,
        "updated_at": now,
    }
    values.update(fields)
    result = await _recipients().update_one(
        {"_id": recipient["_id"], "claim_token": recipient["claim_token"],
         "state": RS_SENDING},
        {"$set": values},
    )
    if result.matched_count == 0:
        logger.warning("Recipient update skipped: claim no longer held")
    return result.matched_count > 0


async def accept_recipient(
    recipient: Dict, wamid: str, now: Optional[datetime] = None
) -> bool:
    """Meta accepted the message. ``send_started_at`` is kept for the record."""
    now = as_utc(now or utcnow())
    return await _finish(
        recipient, RS_ACCEPTED, now, wamid=wamid, accepted_at=now,
        send_started_at=recipient.get("send_started_at"), error=None,
    )


async def skip_recipient(recipient: Dict, reason: str) -> bool:
    return await _finish(recipient, RS_SKIPPED, skip_reason=reason[:200])


async def fail_recipient(recipient: Dict, error: Optional[Dict]) -> bool:
    return await _finish(recipient, "failed", error=error)


async def defer_recipient(
    recipient: Dict, retry_at: datetime, reason: str, error: Optional[Dict] = None
) -> bool:
    return await _finish(
        recipient, RS_DEFERRED, next_attempt_at=as_utc(retry_at),
        skip_reason=reason, error=error,
    )


async def requeue_recipient(
    recipient: Dict, retry_at: Optional[datetime] = None, error: Optional[Dict] = None
) -> bool:
    return await _finish(
        recipient, RS_QUEUED,
        next_attempt_at=as_utc(retry_at) if retry_at else None, error=error,
    )


async def cancel_recipient(recipient: Dict) -> bool:
    return await _finish(recipient, RS_CANCELLED)


async def mark_unknown(
    recipient: Dict, error: Optional[Dict] = None, now: Optional[datetime] = None
) -> bool:
    """The send may or may not have happened. Never resent automatically."""
    now = as_utc(now or utcnow())
    return await _finish(
        recipient, RS_UNKNOWN, now, error=error, unknown_since=now,
        send_started_at=recipient.get("send_started_at"),
    )


async def recover_stale_leases(now: Optional[datetime] = None) -> Dict[str, int]:
    """
    Resolve ``sending`` rows whose lease expired (the worker died).

    No ``send_started_at``: nothing was sent, back to ``queued``. With it: the
    send may have happened, so ``unknown``. Returns ``{"requeued", "unknown"}``.
    """
    now = as_utc(now or utcnow())
    counts = {"requeued": 0, "unknown": 0}
    stale = await _recipients().find(
        {"state": RS_SENDING, "lease_until": {"$lte": now}}
    ).to_list(length=None)
    for row in stale:
        guard = {"_id": row["_id"], "claim_token": row.get("claim_token"),
                 "state": RS_SENDING}
        if row.get("send_started_at") is None:
            update = {"state": RS_QUEUED, "claim_token": None, "lease_until": None,
                      "updated_at": now}
            key = "requeued"
        else:
            update = {"state": RS_UNKNOWN, "claim_token": None, "lease_until": None,
                      "unknown_since": now, "updated_at": now}
            key = "unknown"
        result = await _recipients().update_one(guard, {"$set": update})
        if result.matched_count:
            counts[key] += 1
            if key == "unknown":
                await Database.collection(COL_MESSAGES).update_one(
                    {"client_ref": f"{row['campaign_id']}:{row['_id']}",
                     "wamid": {"$exists": False}},
                    {"$set": {"send_state": "unknown", "updated_at": now}},
                )
    if counts["requeued"] or counts["unknown"]:
        logger.warning(
            "Recovered stale recipients: requeued=%s unknown=%s",
            counts["requeued"], counts["unknown"],
        )
    return counts


async def reconcile_unknown(
    opaque_data: str,
    wamid: str,
    status: str,
    error: Optional[Dict] = None,
    now: Optional[datetime] = None,
) -> bool:
    """
    Resolve an ``unknown`` (or still ``sending``) recipient from a status webhook.

    ``opaque_data`` is the ``biz_opaque_callback_data`` echoed by Meta. Sets the
    wamid on the recipient and the outbound message and moves the recipient to
    the reported state. Returns True if a recipient was updated.
    """
    now = as_utc(now or utcnow())
    campaign_id, _, recipient_id = (opaque_data or "").partition(":")
    state = _STATUS_TO_STATE.get(status)
    if not campaign_id or not recipient_id or state is None:
        return False
    row = await _recipients().find_one(
        {"_id": _key(recipient_id), "campaign_id": campaign_id}
    )
    if row is None or row["state"] not in (RS_UNKNOWN, RS_SENDING):
        return False
    if not can_transition(row["state"], state):
        return False
    fields: Dict[str, Any] = {
        "state": state, "wamid": wamid, "resolved_at": now, "updated_at": now,
    }
    if error:
        fields["error"] = error
    result = await _recipients().update_one(
        {"_id": row["_id"], "state": row["state"]}, {"$set": fields}
    )
    if result.matched_count == 0:
        return False
    await Database.collection(COL_MESSAGES).update_one(
        {"client_ref": opaque_data, "wamid": {"$exists": False}},
        {"$set": {"wamid": wamid, "send_state": "resolved", "updated_at": now}},
    )
    await Database().update_message_status_by_wamid(
        wamid, status, errors=[error] if error else None
    )
    logger.info("Unknown recipient resolved as %s", state)
    return True


async def sweep_stale_unknown(now: Optional[datetime] = None) -> int:
    """
    Alert once for recipients that stayed ``unknown`` longer than
    ``UNKNOWN_RECONCILE_MINUTES``. They stay ``unknown`` for an operator.
    """
    now = as_utc(now or utcnow())
    cutoff = now - timedelta(minutes=settings.UNKNOWN_RECONCILE_MINUTES)
    result = await _recipients().update_many(
        {"state": RS_UNKNOWN, "unknown_since": {"$lte": cutoff},
         "unknown_alerted": {"$ne": True}},
        {"$set": {"unknown_alerted": True}},
    )
    if result.modified_count:
        await send_alert(
            "warning",
            "Recipients stuck in unknown state",
            f"{result.modified_count} sends have no delivery status after "
            f"{settings.UNKNOWN_RECONCILE_MINUTES} minutes. Check them manually; "
            "they are not resent automatically.",
        )
    return result.modified_count


def is_marketing(template: Optional[Dict]) -> bool:
    """True for marketing templates, the only ones held to the send window."""
    return str((template or {}).get("category") or "").lower() == CATEGORY_MARKETING
