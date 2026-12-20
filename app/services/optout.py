"""
Opt-out handling

Detects STOP-style keywords, suppresses the contact and sends exactly one
confirmation. Also applies the marketing preference webhook (user_preferences)
that WhatsApp sends when a user stops or resumes marketing messages.
"""
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from app.config import settings
from app.models.schemas import (
    CATEGORY_MARKETING,
    COL_CONTACTS,
    OPT_OUT_SCOPE_ALL,
    OPT_OUT_SCOPE_MARKETING,
)
from app.services.contacts import find_contact, upsert_contact
from app.services.database import Database
from app.services.suppression import suppress_contact
from app.utils.clock import as_utc, utcnow
from app.utils.logger import logger
from app.utils.phone import normalize_e164
from app.utils.privacy import mask_phone

OPT_OUT_CONFIRMATION = (
    "You have been unsubscribed from Indian Kitchen Foods messages. "
    "You will not receive further messages from us."
)
CHANNEL_KEYWORD = "keyword"
CHANNEL_BUTTON = "button"
CHANNEL_USER_PREFERENCES = "user_preferences"
_PREFERENCE_CATEGORY = "marketing_messages"
_TRAILING_PUNCTUATION = ".!"


def _normalize(text: Optional[str]) -> str:
    return " ".join((text or "").split()).lower().rstrip(_TRAILING_PUNCTUATION)


def opt_out_keywords() -> frozenset:
    """The configured opt-out keywords, normalized."""
    return frozenset(
        k for k in (_normalize(part) for part in settings.OPT_OUT_KEYWORDS.split(","))
        if k
    )


def is_opt_out_keyword(text: Optional[str]) -> bool:
    """
    True when the whole message is an opt-out keyword.

    Matching ignores case, surrounding and repeated whitespace and a trailing
    "." or "!". It is an exact match, so "stop talking nonsense" is not an
    opt-out.
    """
    return _normalize(text) in opt_out_keywords()


def _recipient_for(contact: Dict) -> Optional[str]:
    phone = contact.get("phone_e164")
    if phone:
        return phone.lstrip("+")
    return contact.get("bsuid")


async def apply_opt_out(
    contact: Dict,
    channel: str,
    whatsapp: Any = None,
    recipient: Optional[str] = None,
) -> bool:
    """
    Suppress a contact for every category and send one confirmation.

    The confirmation is claimed atomically through opt_out_confirmation_sent, so
    a repeated STOP, a replayed webhook or a concurrent worker sends nothing
    more. If the send fails the claim is released and the error re-raised, so
    the redelivered event sends it once. Returns True when a confirmation was
    sent.
    """
    contacts = Database.collection(COL_CONTACTS)
    current = await contacts.find_one({"_id": contact["_id"]})
    if current is None:
        return False
    if not current.get("suppressed"):
        await suppress_contact(
            current["_id"], reason="user_opt_out", scope=OPT_OUT_SCOPE_ALL, source=channel
        )
    claimed = await contacts.find_one_and_update(
        {"_id": current["_id"], "opt_out_confirmation_sent": {"$ne": True}},
        {"$set": {"opt_out_confirmation_sent": True}},
    )
    if claimed is None:
        return False
    try:
        if whatsapp is None:
            from app.services.whatsapp import WhatsAppService

            whatsapp = WhatsAppService()
        to = recipient or _recipient_for(current)
        await whatsapp.send_text_message(to=to, message=OPT_OUT_CONFIRMATION)
    except Exception:
        await contacts.update_one(
            {"_id": current["_id"]}, {"$set": {"opt_out_confirmation_sent": False}}
        )
        raise
    logger.info("Opt-out confirmed via %s", channel)
    return True


def _preference_time(preference: Dict) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(int(preference["timestamp"]), tz=timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


async def _apply_preference(preference: Dict) -> None:
    value = preference.get("value")
    if preference.get("category") != _PREFERENCE_CATEGORY or value not in (
        "stop",
        "resume",
    ):
        return
    phone: Optional[str] = None
    if preference.get("wa_id"):
        try:
            phone = normalize_e164("+" + str(preference["wa_id"]))
        except ValueError:
            phone = None
    bsuid = preference.get("user_id") or None
    if not phone and not bsuid:
        return
    sent_at = _preference_time(preference)
    contacts = Database.collection(COL_CONTACTS)
    if value == "stop":
        contact, _ = await upsert_contact(phone_e164=phone, bsuid=bsuid)
    else:
        contact = await find_contact(phone, bsuid)
        if contact is None:
            return
    last = contact.get("marketing_preference_at")
    if sent_at and last and sent_at < as_utc(last):
        return  # an older event delivered after a newer one
    opt_out = contact.get("opt_out") or {}
    now = utcnow()
    if value == "stop":
        if contact.get("suppressed") or opt_out.get("scope") in (
            OPT_OUT_SCOPE_ALL,
            OPT_OUT_SCOPE_MARKETING,
        ):
            return  # already blocked: a replay writes nothing
        had_marketing = CATEGORY_MARKETING in (
            (contact.get("opt_in") or {}).get("categories") or []
        )
        await suppress_contact(
            contact["_id"],
            reason="user_preference_stop",
            scope=OPT_OUT_SCOPE_MARKETING,
            source=CHANNEL_USER_PREFERENCES,
        )
        await contacts.update_one(
            {"_id": contact["_id"]},
            {"$set": {
                "opt_out.had_marketing_opt_in": had_marketing,
                "marketing_preference_at": sent_at or now,
            }},
        )
        return
    # resume: only a marketing-scope opt-out is lifted. A STOP keyword (scope
    # "all") stays in force.
    if contact.get("suppressed") or opt_out.get("scope") != OPT_OUT_SCOPE_MARKETING:
        return
    update: Dict[str, Any] = {
        "$unset": {"opt_out": "", "suppressed_reason": ""},
        "$set": {"marketing_preference_at": sent_at or now, "updated_at": now},
    }
    if opt_out.get("had_marketing_opt_in"):
        update["$addToSet"] = {"opt_in.categories": CATEGORY_MARKETING}
    await contacts.update_one({"_id": contact["_id"]}, update)


async def handle_user_preferences(value: Dict) -> None:
    """Handle a user_preferences webhook change (marketing stop and resume)."""
    for preference in (value or {}).get("user_preferences") or []:
        if not isinstance(preference, dict):
            continue
        await _apply_preference(preference)
        logger.info(
            "User preference %s for %s",
            preference.get("value"),
            mask_phone(str(preference.get("wa_id") or preference.get("user_id") or "")),
        )
