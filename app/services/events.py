"""
Webhook event pipeline.

Every webhook body is stored first (``webhook_events``, unique by the sha256 of
the raw body), so Meta can be answered immediately and nothing is lost if
processing fails or the process dies. Processing runs under a lease with a
claim token. A failed event is retried with backoff until EVENT_MAX_ATTEMPTS and
is then marked ``dead`` with an alert. ``reprocess_pending`` is the sweeper that
picks up failed events and events whose lease expired (a crash).

Handlers must be idempotent per message: the inbound handler already claims each
message id, so retrying a whole event never repeats a reply.
"""
import asyncio
import hashlib
import importlib
import uuid
from datetime import timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.models.schemas import (
    COL_WEBHOOK_EVENTS,
    EVENT_DEAD,
    EVENT_DONE,
    EVENT_FAILED,
    EVENT_PROCESSING,
    EVENT_RECEIVED,
)
from app.services.alerts import send_alert
from app.services.database import Database
from app.utils.clock import utcnow
from app.utils.logger import logger

# Dotted paths, resolved on every use so this module imports none of its
# targets and a replaced attribute (for example in tests) is honored.
# "messages" and "statuses" are the two lists inside a "messages" change.
DISPATCH: Dict[str, str] = {
    "messages": "app.routers.webhook.message_handler.process_message",
    "statuses": "app.routers.webhook.message_handler.process_status",
    "message_template_status_update": "app.services.templates.handle_template_event",
    "message_template_quality_update": "app.services.templates.handle_template_event",
    "phone_number_quality_update": "app.services.account_events.handle_account_event",
    "account_update": "app.services.account_events.handle_account_event",
    "account_alerts": "app.services.account_events.handle_account_event",
    "business_capability_update": "app.services.account_events.handle_account_event",
    "user_preferences": "app.services.optout.handle_user_preferences",
}

_MAX_BACKOFF_SECONDS = 3600
_SWEEP_BATCH = 50
_PENDING_STATES = [EVENT_RECEIVED, EVENT_FAILED, EVENT_PROCESSING]


def resolve_target(path: str) -> Callable:
    """Import the longest module prefix of a dotted path, then walk attributes."""
    parts = path.split(".")
    for split in range(len(parts) - 1, 0, -1):
        module_name = ".".join(parts[:split])
        try:
            target: Any = importlib.import_module(module_name)
        except ModuleNotFoundError as error:
            # Only skip when the prefix itself is not a module.
            if error.name and not module_name.startswith(error.name):
                raise
            continue
        for attribute in parts[split:]:
            target = getattr(target, attribute)
        return target
    raise ImportError(f"Cannot resolve dispatch target {path}")


def event_id_for(raw_body: bytes) -> str:
    """The event id is the sha256 of the raw request body."""
    return hashlib.sha256(raw_body).hexdigest()


def _collection():
    return Database.collection(COL_WEBHOOK_EVENTS)


async def persist_event(raw_body: bytes, payload: Dict) -> Tuple[str, bool]:
    """
    Store a webhook body before processing it.
    Returns ``(event_id, needs_processing)``. A repeat delivery of a body that is
    already done or dead is acknowledged without processing. Raises when the
    event cannot be stored, so the caller can answer 503 and let Meta redeliver.
    """
    event_id = event_id_for(raw_body)
    now = utcnow()
    try:
        await _collection().insert_one({
            "event_id": event_id,
            "state": EVENT_RECEIVED,
            "attempts": 0,
            "lease_until": now,
            "last_error": None,
            "payload": payload,
            "expires_at": now + timedelta(days=settings.WEBHOOK_EVENT_RETENTION_DAYS),
            "created_at": now,
            "updated_at": now,
        })
        return event_id, True
    except DuplicateKeyError:
        existing = await _collection().find_one(
            {"event_id": event_id}, {"state": 1}
        )
        needs_processing = bool(existing) and existing.get("state") in _PENDING_STATES
        return event_id, needs_processing


async def _claim(event_id: str) -> Optional[Dict]:
    """Take the lease on an event that is pending and not leased by someone else."""
    now = utcnow()
    token = uuid.uuid4().hex
    return await _collection().find_one_and_update(
        {
            "event_id": event_id,
            "state": {"$in": _PENDING_STATES},
            "lease_until": {"$lte": now},
        },
        {
            "$set": {
                "state": EVENT_PROCESSING,
                "lease_until": now + timedelta(seconds=settings.EVENT_LEASE_SECONDS),
                "claim_token": token,
                "updated_at": now,
            },
            "$inc": {"attempts": 1},
        },
        return_document=ReturnDocument.AFTER,
    )


async def _mark_done(event: Dict) -> None:
    await _collection().update_one(
        {"event_id": event["event_id"], "claim_token": event["claim_token"]},
        {"$set": {
            "state": EVENT_DONE,
            "lease_until": None,
            "last_error": None,
            "updated_at": utcnow(),
        }},
    )


async def _mark_failed(event: Dict, error: BaseException) -> None:
    """Record a failure: retry later with backoff, or dead-letter at the limit."""
    attempts = event.get("attempts", 1)
    now = utcnow()
    error_name = type(error).__name__  # never the message: it may hold PII
    dead = attempts >= settings.EVENT_MAX_ATTEMPTS
    backoff = min(
        settings.EVENT_RETRY_INTERVAL_SECONDS * (2 ** max(attempts - 1, 0)),
        _MAX_BACKOFF_SECONDS,
    )
    result = await _collection().update_one(
        {"event_id": event["event_id"], "claim_token": event["claim_token"]},
        {"$set": {
            "state": EVENT_DEAD if dead else EVENT_FAILED,
            "lease_until": now if dead else now + timedelta(seconds=backoff),
            "last_error": error_name,
            "updated_at": now,
        }},
    )
    if dead and result.matched_count:
        await _alert_dead(event["event_id"], attempts, error_name)


async def _alert_dead(event_id: str, attempts: int, error_name: str) -> None:
    logger.error(
        "Webhook event %s dead-lettered after %s attempts (%s)",
        event_id[:12], attempts, error_name,
    )
    await send_alert(
        "error",
        "Webhook event dead-lettered",
        f"event_id={event_id[:12]} attempts={attempts} last_error={error_name}",
    )


async def _dispatch_change(change: Dict) -> None:
    """Route one entry change to its handler."""
    field = change.get("field") or "messages"
    value = change.get("value")
    if not isinstance(value, dict):
        value = {}
    if field == "messages":
        process_message = resolve_target(DISPATCH["messages"])
        for message in value.get("messages", []):
            await process_message(message, value)
        process_status = resolve_target(DISPATCH["statuses"])
        for status in value.get("statuses", []):
            await process_status(status)
        if value.get("errors"):
            logger.warning(
                "Webhook contained Meta errors: %s", _safe_error_summary(value["errors"])
            )
        return
    path = DISPATCH.get(field)
    if path is None:
        logger.info("Ignoring unsupported webhook field %s", field)
        return
    handler = resolve_target(path)
    if field == "user_preferences":
        await handler(value)
    else:
        await handler(field, value)


async def _run(payload: Dict) -> None:
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            await _dispatch_change(change)


async def process_event(event_id: str) -> bool:
    """
    Process one stored event under a lease. Never raises.
    Returns True when this call handled it to completion.
    """
    try:
        event = await _claim(event_id)
    except Exception as error:
        logger.error("Could not claim webhook event %s: %s", event_id[:12], type(error).__name__)
        return False
    if event is None:
        return False
    try:
        await _run(event.get("payload") or {})
    except Exception as error:
        logger.error(
            "Webhook event %s failed on attempt %s: %s",
            event_id[:12], event.get("attempts"), type(error).__name__,
            exc_info=True,
        )
        try:
            await _mark_failed(event, error)
        except Exception:
            logger.error("Could not record failure of event %s", event_id[:12], exc_info=True)
        return False
    try:
        await _mark_done(event)
    except Exception:
        # The lease expires and the sweeper retries; handlers are idempotent.
        logger.error("Could not mark event %s done", event_id[:12], exc_info=True)
        return False
    return True


async def _dead_letter_exhausted() -> None:
    """Events whose worker crashed on the last allowed attempt can never be claimed again."""
    now = utcnow()
    cursor = _collection().find({
        "state": EVENT_PROCESSING,
        "lease_until": {"$lte": now},
        "attempts": {"$gte": settings.EVENT_MAX_ATTEMPTS},
    }).limit(_SWEEP_BATCH)
    async for event in cursor:
        result = await _collection().update_one(
            {"event_id": event["event_id"], "state": EVENT_PROCESSING,
             "attempts": event["attempts"]},
            {"$set": {
                "state": EVENT_DEAD,
                "lease_until": now,
                "last_error": "LeaseExpired",
                "updated_at": now,
            }},
        )
        if result.matched_count:
            await _alert_dead(event["event_id"], event["attempts"], "LeaseExpired")


async def reprocess_pending() -> int:
    """
    Sweeper: retry failed events and recover events whose lease expired.
    Returns the number of events completed in this pass.
    """
    await _dead_letter_exhausted()
    now = utcnow()
    cursor = _collection().find(
        {
            "state": {"$in": _PENDING_STATES},
            "lease_until": {"$lte": now},
            "attempts": {"$lt": settings.EVENT_MAX_ATTEMPTS},
        },
        {"event_id": 1},
    ).sort("created_at", 1).limit(_SWEEP_BATCH)
    event_ids: List[str] = [doc["event_id"] async for doc in cursor]
    completed = 0
    for event_id in event_ids:
        if await process_event(event_id):
            completed += 1
    return completed


async def run_sweeper() -> None:
    """Run reprocess_pending forever every EVENT_RETRY_INTERVAL_SECONDS."""
    while True:
        await asyncio.sleep(max(settings.EVENT_RETRY_INTERVAL_SECONDS, 1))
        try:
            await reprocess_pending()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.error("Webhook sweeper pass failed: %s", type(error).__name__)


def _safe_error_summary(errors: list) -> list:
    return [
        {
            "code": error.get("code"),
            "title": error.get("title"),
            "message": error.get("message"),
        }
        for error in errors
        if isinstance(error, dict)
    ]
