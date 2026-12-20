"""
Suppression
Marks contacts that must not be messaged and answers whether a contact is blocked.
"""
from datetime import datetime
from typing import Any, Dict, Optional

from bson import ObjectId
from bson.errors import InvalidId

from app.models.schemas import (
    CATEGORY_MARKETING,
    COL_CONTACTS,
    COL_SUPPRESSIONS,
    OPT_IN_OPTED_OUT,
    OPT_OUT_SCOPE_ALL,
    OPT_OUT_SCOPE_MARKETING,
)
from app.services.database import Database
from app.utils.clock import as_utc, utcnow
from app.utils.logger import logger


def _contact_key(contact_id: Any) -> Any:
    """Contact ids are ObjectIds, but callers may pass their string form."""
    if isinstance(contact_id, str):
        try:
            return ObjectId(contact_id)
        except (InvalidId, TypeError):
            return contact_id
    return contact_id


async def suppress_contact(
    contact_id: Any, reason: str, scope: str = OPT_OUT_SCOPE_ALL, source: str = ""
) -> bool:
    """
    Suppress a contact and write an audit row to the suppressions collection.

    scope "all" blocks every message category. scope "marketing" only removes
    marketing consent. Returns False if the contact does not exist.
    """
    if scope not in (OPT_OUT_SCOPE_ALL, OPT_OUT_SCOPE_MARKETING):
        raise ValueError(f"Invalid suppression scope: {scope}")
    now = utcnow()
    contacts = Database.collection(COL_CONTACTS)
    key = _contact_key(contact_id)
    opt_out = {"timestamp": now, "reason": reason, "channel": source, "scope": scope}
    update: Dict[str, Any] = {
        "$set": {"opt_out": opt_out, "suppressed_reason": reason, "updated_at": now}
    }
    if scope == OPT_OUT_SCOPE_ALL:
        update["$set"]["suppressed"] = True
        update["$set"]["opt_in.status"] = OPT_IN_OPTED_OUT
    else:
        update["$pull"] = {"opt_in.categories": CATEGORY_MARKETING}

    contact = await contacts.find_one_and_update({"_id": key}, update)
    if contact is None:
        return False
    await Database.collection(COL_SUPPRESSIONS).insert_one({
        "contact_id": contact["_id"],
        "phone_e164": contact.get("phone_e164"),
        "bsuid": contact.get("bsuid"),
        "reason": reason,
        "scope": scope,
        "source": source,
        "created_at": now,
    })
    logger.info("Contact suppressed: reason=%s scope=%s", reason, scope)
    return True


def is_suppressed(contact: Dict, category: str = CATEGORY_MARKETING) -> bool:
    """
    Return True if the contact must not receive a message of this category.

    category defaults to marketing, the strictest case. A contact suppressed with
    scope "all" is blocked for every category. A marketing-scope opt-out or an
    active marketing block only blocks marketing.
    """
    if contact.get("suppressed"):
        return True
    if (contact.get("opt_in") or {}).get("status") == OPT_IN_OPTED_OUT:
        return True
    opt_out = contact.get("opt_out") or {}
    if opt_out.get("scope") == OPT_OUT_SCOPE_ALL:
        return True
    if category == CATEGORY_MARKETING:
        if opt_out.get("scope") == OPT_OUT_SCOPE_MARKETING:
            return True
        blocked_until: Optional[datetime] = contact.get("marketing_blocked_until")
        if blocked_until is not None and as_utc(blocked_until) > utcnow():
            return True
    return False


async def set_marketing_block(contact_id: Any, until: datetime) -> bool:
    """Block marketing messages to a contact until the given time."""
    result = await Database.collection(COL_CONTACTS).update_one(
        {"_id": _contact_key(contact_id)},
        {"$set": {"marketing_blocked_until": until, "updated_at": utcnow()}},
    )
    return result.matched_count > 0