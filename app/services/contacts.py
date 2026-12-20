"""
Contacts and opt-in

Contacts are keyed on the E.164 phone number and/or the business-scoped user ID
(BSUID). A contact only receives outbound templates for the categories it has
opted in to, with the evidence (source, consent text, timestamp) stored.
"""
import csv
import io
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.models.schemas import (
    CATEGORIES,
    COL_CONTACTS,
    OPT_IN_OPTED_IN,
    OPT_IN_PENDING,
)
from app.services.database import Database
from app.utils.clock import as_utc, utcnow
from app.utils.logger import logger
from app.utils.phone import normalize_e164

_CSV_PHONE_COLUMNS = ("phone", "phone_e164", "phone_number")
_CSV_KNOWN_COLUMNS = {
    *_CSV_PHONE_COLUMNS,
    "bsuid",
    "name",
    "language",
    "country",
    "timezone",
    "opt_in_source",
    "opt_in_consent_text",
    "opt_in_timestamp",
    "categories",
    "evidence_ref",
}
_MAX_FUTURE_SKEW = timedelta(days=1)


@dataclass
class ImportResult:
    """Outcome of a CSV import: rows stored and rows refused with the reason."""

    accepted: int = 0
    rejected: List[Dict[str, Any]] = field(default_factory=list)


def _contacts():
    return Database.collection(COL_CONTACTS)


def _object_id(contact_id: Any) -> Any:
    if isinstance(contact_id, str):
        try:
            return ObjectId(contact_id)
        except Exception:
            return contact_id
    return contact_id


async def find_contact(
    phone_e164: Optional[str] = None, bsuid: Optional[str] = None
) -> Optional[Dict]:
    """Find a contact by phone first, then by BSUID."""
    if phone_e164:
        contact = await _contacts().find_one({"phone_e164": phone_e164})
        if contact:
            return contact
    if bsuid:
        return await _contacts().find_one({"bsuid": bsuid})
    return None


async def get_contact(contact_id: Any) -> Optional[Dict]:
    """Load a contact by its id (ObjectId or its string form)."""
    return await _contacts().find_one({"_id": _object_id(contact_id)})


async def upsert_contact(
    phone_e164: Optional[str] = None,
    bsuid: Optional[str] = None,
    name: Optional[str] = None,
    **fields: Any,
) -> Tuple[Dict, bool]:
    """
    Find or create a contact by phone or BSUID.

    When the contact is found by one identifier, the other is linked if it is
    new. Extra fields are written with $set, but None values are ignored.
    Returns (contact, created).
    """
    if not phone_e164 and not bsuid:
        raise ValueError("A phone number or a BSUID is required")
    now = utcnow()
    contact = await find_contact(phone_e164, bsuid)
    created = False
    if contact is None:
        doc: Dict[str, Any] = {
            "attributes": {},
            "opt_in": {"status": OPT_IN_PENDING, "categories": []},
            "suppressed": False,
            "undeliverable_count": 0,
            "created_at": now,
            "updated_at": now,
        }
        if phone_e164:
            doc["phone_e164"] = phone_e164
        if bsuid:
            doc["bsuid"] = bsuid
        if name:
            doc["name"] = name
        doc.update({k: v for k, v in fields.items() if v is not None})
        try:
            result = await _contacts().insert_one(doc)
            doc["_id"] = result.inserted_id
            return doc, True
        except DuplicateKeyError:
            # Lost a race with another writer: fall through to the update path.
            contact = await find_contact(phone_e164, bsuid)
            if contact is None:
                raise
    updates: Dict[str, Any] = {
        k: v for k, v in fields.items() if v is not None
    }
    if phone_e164 and not contact.get("phone_e164"):
        updates["phone_e164"] = phone_e164
    if bsuid and not contact.get("bsuid"):
        updates["bsuid"] = bsuid
    if name and not contact.get("name"):
        updates["name"] = name
    if updates:
        updates["updated_at"] = now
        await _contacts().update_one({"_id": contact["_id"]}, {"$set": updates})
        contact = {**contact, **updates}
    return contact, created


def has_opted_out(contact: Dict) -> bool:
    """True if the contact ever opted out (STOP, user preference, suppression)."""
    return bool(
        contact.get("suppressed")
        or contact.get("opt_out")
        or (contact.get("opt_in") or {}).get("status") == "opted_out"
    )


async def record_opt_in(
    contact_id: Any,
    source: str,
    consent_text: str,
    timestamp: datetime,
    categories: List[str],
    evidence_ref: Optional[str] = None,
    override_suppression: bool = False,
) -> bool:
    """
    Store the opt-in evidence for a contact.

    A contact that opted out is never re-enabled unless override_suppression is
    set (used only for an explicit consent event such as "resume"). Returns
    False when the contact is missing or blocked by an earlier opt-out.
    """
    clean = [c for c in dict.fromkeys(categories) if c in CATEGORIES]
    if not clean:
        raise ValueError("At least one valid category is required")
    contact = await get_contact(contact_id)
    if contact is None:
        return False
    if has_opted_out(contact) and not override_suppression:
        return False
    existing = (contact.get("opt_in") or {}).get("categories") or []
    if (contact.get("opt_in") or {}).get("status") == OPT_IN_OPTED_IN:
        clean = list(dict.fromkeys([*existing, *clean]))
    now = utcnow()
    update: Dict[str, Any] = {
        "$set": {
            "opt_in": {
                "status": OPT_IN_OPTED_IN,
                "categories": clean,
                "source": source,
                "consent_text": consent_text,
                "timestamp": timestamp,
                "evidence_ref": evidence_ref,
            },
            "updated_at": now,
        }
    }
    if has_opted_out(contact):
        update["$set"]["suppressed"] = False
        update["$unset"] = {
            "opt_out": "",
            "suppressed_reason": "",
            "opt_out_confirmation_sent": "",
        }
    await _contacts().update_one({"_id": contact["_id"]}, update)
    return True


async def touch_inbound(contact_id: Any) -> None:
    """Record that the contact just messaged us (opens the 24h service window)."""
    now = utcnow()
    await _contacts().update_one(
        {"_id": _object_id(contact_id)},
        {"$set": {"last_inbound_at": now, "updated_at": now}},
    )


def _parse_timestamp(raw: str) -> datetime:
    value = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return as_utc(value)


def _parse_categories(raw: str) -> List[str]:
    parts = raw.replace(";", "|").replace(",", "|").split("|")
    return [p.strip().lower() for p in parts if p.strip()]


def _read_csv_text(text_or_path: Union[str, Path]) -> str:
    if isinstance(text_or_path, Path):
        return text_or_path.read_text(encoding="utf-8-sig")
    if "\n" not in text_or_path and len(text_or_path) < 1024 and os.path.isfile(
        text_or_path
    ):
        return Path(text_or_path).read_text(encoding="utf-8-sig")
    return text_or_path.lstrip("\ufeff")


def _validate_row(row: Dict[str, str]) -> Tuple[Optional[Dict], Optional[str]]:
    """Return (parsed fields, None) or (None, reason)."""
    get = lambda key: (row.get(key) or "").strip()  # noqa: E731
    missing = [
        key
        for key in (
            "opt_in_source",
            "opt_in_consent_text",
            "opt_in_timestamp",
            "categories",
        )
        if not get(key)
    ]
    if missing:
        return None, "missing opt-in evidence: " + ", ".join(missing)
    raw_phone = next((get(c) for c in _CSV_PHONE_COLUMNS if get(c)), "")
    try:
        phone = normalize_e164(raw_phone, settings.DEFAULT_COUNTRY_CODE)
    except ValueError:
        return None, "invalid phone number"
    try:
        timestamp = _parse_timestamp(get("opt_in_timestamp"))
    except ValueError:
        return None, "invalid opt_in_timestamp"
    if timestamp > utcnow() + _MAX_FUTURE_SKEW:
        return None, "opt_in_timestamp is in the future"
    categories = _parse_categories(get("categories"))
    if not categories or any(c not in CATEGORIES for c in categories):
        return None, "invalid categories"
    attributes = {
        key: value.strip()
        for key, value in row.items()
        if key and key not in _CSV_KNOWN_COLUMNS and value and value.strip()
    }
    return {
        "phone": phone,
        "bsuid": get("bsuid") or None,
        "name": get("name") or None,
        "language": get("language") or None,
        "country": get("country") or None,
        "timezone": get("timezone") or None,
        "source": get("opt_in_source"),
        "consent_text": get("opt_in_consent_text"),
        "timestamp": timestamp,
        "categories": categories,
        "evidence_ref": get("evidence_ref") or None,
        "attributes": attributes,
    }, None


async def import_csv(
    text_or_path: Union[str, Path], source_hint: str = ""
) -> ImportResult:
    """
    Import contacts with opt-in evidence from CSV text or a file path.

    Each row needs a valid phone number plus opt_in_source,
    opt_in_consent_text, opt_in_timestamp (ISO 8601) and categories
    (marketing, utility, authentication; separated by "|" or ";"). Rows
    without that evidence, with an invalid phone, or for a contact that opted
    out are rejected with a reason. source_hint labels the file (stored as
    import_source) and never replaces a missing opt_in_source. Row numbers
    count the header as row 1.
    """
    result = ImportResult()
    reader = csv.DictReader(io.StringIO(_read_csv_text(text_or_path)))
    if reader.fieldnames:
        reader.fieldnames = [(n or "").strip().lower() for n in reader.fieldnames]
    for index, row in enumerate(reader, start=2):
        parsed, reason = _validate_row(row)
        if parsed is None:
            result.rejected.append({"row": index, "reason": reason})
            continue
        extra: Dict[str, Any] = {
            "language": parsed["language"],
            "country": parsed["country"],
            "timezone": parsed["timezone"],
        }
        if source_hint:
            extra["import_source"] = source_hint
        contact, _ = await upsert_contact(
            phone_e164=parsed["phone"],
            bsuid=parsed["bsuid"],
            name=parsed["name"],
            **extra,
        )
        stored = await record_opt_in(
            contact["_id"],
            parsed["source"],
            parsed["consent_text"],
            parsed["timestamp"],
            parsed["categories"],
            evidence_ref=parsed["evidence_ref"],
        )
        if not stored:
            result.rejected.append({"row": index, "reason": "contact has opted out"})
            continue
        if parsed["attributes"]:
            await _contacts().update_one(
                {"_id": contact["_id"]},
                {"$set": {
                    f"attributes.{key}": value
                    for key, value in parsed["attributes"].items()
                }},
            )
        result.accepted += 1
    logger.info(
        "Contact import finished: accepted=%d rejected=%d",
        result.accepted,
        len(result.rejected),
    )
    return result
