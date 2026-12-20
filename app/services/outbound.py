"""
Outbound template sending.

``build_template_payload`` turns a stored template and per-recipient parameters
into the Cloud API payload. ``check_eligibility`` is the send gate (consent,
suppression, template state). ``send_template_message`` persists the outbound
document around the Meta call and classifies every failure so the campaign
worker knows what to do next.

Crash safety: the outbound document is written with ``send_state="sending"``
before the call and the wamid after it. After a 5xx, a timeout or any
connection error that may have reached Meta the result is ``unknown``. A send
is never retried blindly, because that can message a customer twice.

Template parameters (``params``) are given per component:

* ``body``: a list (positional, or named in placeholder order) or a dict
  (``{"first_name": "Asha"}`` or ``{"1": "Asha"}``)
* ``header``: for a TEXT header the same shape as ``body``; for an IMAGE header
  an https URL string or ``{"link": url}`` / ``{"id": media_id}``
* ``buttons``: ``{"0": "suffix"}`` or a list indexed by button position. A URL
  button with a placeholder needs its suffix. A quick-reply button may carry a
  payload.
"""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp
from pymongo import ReturnDocument

from app.config import settings
from app.models.schemas import (
    CATEGORIES,
    CATEGORY_MARKETING,
    COL_CONTACTS,
    COL_MESSAGES,
    COL_TEMPLATES,
    DIRECTION_OUTBOUND,
    OPT_IN_OPTED_IN,
    OPT_OUT_SCOPE_MARKETING,
)
from app.models.states import MSG_ACCEPTED, MSG_FAILED
from app.services import meta_errors
from app.services.account_events import open_circuit
from app.services.alerts import send_alert
from app.services.database import Database
from app.services.rate_limiter import backoff_seconds
from app.services.suppression import (
    is_suppressed,
    set_marketing_block,
    suppress_contact,
)
from app.services.whatsapp import WhatsAppAPIError, WhatsAppService
from app.utils.clock import as_utc, utcnow
from app.utils.logger import logger
from app.utils.phone import normalize_e164, to_wa_id
from app.utils.privacy import mask_phone

# Send outcomes
ACCEPTED = "accepted"
FAILED = "failed"
DEFERRED = "deferred"
REQUEUE = "requeue"
UNKNOWN = "unknown"
SKIPPED = "skipped"
ABORTED = "aborted"

MAX_ATTEMPTS = 5
MAX_DEFER_24H_ATTEMPTS = 3
UNDELIVERABLE_SUPPRESS_AFTER = 3
PAUSED_TEMPLATE_RETRY_SECONDS = 3600
DAY_SECONDS = 24 * 60 * 60

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
_NEWLINES_RE = re.compile(r"\s*[\r\n\t]+\s*")
_SPACES_RE = re.compile(r" {4,}")
_ERROR_TEXT_LIMIT = 300

BeforeSend = Callable[[], Awaitable[bool]]


class ParamError(ValueError):
    """Template parameters do not fit the template. Never contains values."""


@dataclass
class SendOutcome:
    """What happened to one send attempt and what the caller should do next."""

    result: str
    wamid: Optional[str] = None
    message_status: Optional[str] = None
    reason: Optional[str] = None
    retry_at: Optional[datetime] = None
    error: Optional[Dict[str, Any]] = None
    resync_templates: bool = False


# Payload ---------------------------------------------------------------


def extract_placeholders(text: Optional[str]) -> List[str]:
    """Placeholder names in ``text`` (``{{1}}``, ``{{first_name}}``), unique, in order."""
    seen: List[str] = []
    for name in _PLACEHOLDER_RE.findall(text or ""):
        if name not in seen:
            seen.append(name)
    return seen


def _ordered_names(names: List[str]) -> Tuple[List[str], bool]:
    """Return (names in send order, named?). Positional ones must be 1..n."""
    if all(name.isdigit() for name in names):
        ordered = sorted(names, key=int)
        if [int(n) for n in ordered] != list(range(1, len(ordered) + 1)):
            raise ParamError("positional placeholders must be numbered 1..n")
        return ordered, False
    if any(name.isdigit() for name in names):
        raise ParamError("template mixes positional and named placeholders")
    return list(names), True


def _clean(value: Any, label: str) -> str:
    """Meta rejects newlines, tabs and 4+ consecutive spaces in parameters."""
    text = "" if value is None else str(value)
    text = _SPACES_RE.sub("   ", _NEWLINES_RE.sub(" ", text)).strip()
    if not text:
        raise ParamError(f"{label} parameter is empty")
    return text


def _align(spec: Any, names: List[str], label: str) -> List[Any]:
    """Match caller-provided values to the placeholder names, in order."""
    if spec is None:
        spec = []
    if isinstance(spec, (str, int, float)) and not isinstance(spec, bool):
        spec = [spec]
    if isinstance(spec, dict):
        provided = {str(key): value for key, value in spec.items()}
        if set(provided) != set(names):
            raise ParamError(f"{label} parameter names do not match the template")
        return [provided[name] for name in names]
    if isinstance(spec, (list, tuple)):
        if len(spec) != len(names):
            raise ParamError(
                f"{label} expects {len(names)} parameters, got {len(spec)}"
            )
        return list(spec)
    raise ParamError(f"{label} parameters have an unsupported type")


def _text_parameters(spec: Any, names: List[str], label: str) -> List[Dict]:
    ordered, named = _ordered_names(names)
    values = _align(spec, ordered, label)
    parameters = []
    for name, value in zip(ordered, values):
        parameter: Dict[str, Any] = {"type": "text"}
        if named:
            parameter["parameter_name"] = name
        parameter["text"] = _clean(value, label)
        parameters.append(parameter)
    return parameters


def _image_parameter(spec: Any) -> Dict:
    if isinstance(spec, str):
        spec = {"link": spec}
    if not isinstance(spec, dict) or bool(spec.get("link")) == bool(spec.get("id")):
        raise ParamError("image header needs exactly one of a link or a media id")
    if spec.get("link"):
        link = str(spec["link"]).strip()
        if urlparse(link).scheme != "https":
            raise ParamError("image header link must be an https URL")
        return {"type": "image", "image": {"link": link}}
    return {"type": "image", "image": {"id": str(spec["id"]).strip()}}


def _button_value(params: Dict, index: int) -> Any:
    buttons = params.get("buttons")
    if isinstance(buttons, dict):
        for key in (index, str(index)):
            if key in buttons:
                return buttons[key]
    elif isinstance(buttons, (list, tuple)) and index < len(buttons):
        return buttons[index]
    return None


def _component(template: Dict, kind: str) -> Optional[Dict]:
    for component in template.get("components") or []:
        if str(component.get("type", "")).upper() == kind:
            return component
    return None


def _header_component(template: Dict, params: Dict) -> Optional[Dict]:
    header = _component(template, "HEADER")
    if header is None:
        return None
    fmt = str(header.get("format") or "TEXT").upper()
    if fmt == "TEXT":
        names = extract_placeholders(header.get("text"))
        spec = params.get("header")
        if not names:
            if spec:
                raise ParamError("header takes no parameters")
            return None
        return {"type": "header", "parameters": _text_parameters(spec, names, "header")}
    if fmt == "IMAGE":
        return {"type": "header", "parameters": [_image_parameter(params.get("header"))]}
    raise ParamError(f"unsupported header format {fmt}")


def _body_component(template: Dict, params: Dict) -> Optional[Dict]:
    body = _component(template, "BODY")
    if body is None:
        raise ParamError("template has no body")
    names = extract_placeholders(body.get("text"))
    spec = params.get("body")
    if not names:
        if spec:
            raise ParamError("body takes no parameters")
        return None
    return {"type": "body", "parameters": _text_parameters(spec, names, "body")}


def _button_components(template: Dict, params: Dict) -> List[Dict]:
    group = _component(template, "BUTTONS")
    components: List[Dict] = []
    for index, button in enumerate((group or {}).get("buttons") or []):
        kind = str(button.get("type", "")).upper()
        value = _button_value(params, index)
        if kind == "URL":
            if not extract_placeholders(button.get("url")):
                continue
            if value is None:
                raise ParamError(f"button {index} needs a URL suffix")
            components.append({
                "type": "button",
                "sub_type": "url",
                "index": str(index),
                "parameters": [{"type": "text", "text": _clean(value, "button")}],
            })
        elif kind == "QUICK_REPLY":
            if value is not None:
                components.append({
                    "type": "button",
                    "sub_type": "quick_reply",
                    "index": str(index),
                    "parameters": [{"type": "payload", "payload": _clean(value, "button")}],
                })
        elif kind != "PHONE_NUMBER":
            raise ParamError(f"unsupported button type {kind}")
    return components


def build_components(template: Dict, params: Optional[Dict]) -> List[Dict]:
    """Build the ``components`` list for a send. Raises ``ParamError``."""
    params = params or {}
    components = [
        _header_component(template, params),
        _body_component(template, params),
    ]
    return [c for c in components if c] + _button_components(template, params)


def _template_category(template: Dict) -> str:
    return str(template.get("category") or "").lower()


def build_template_payload(
    contact: Dict,
    template: Dict,
    params: Optional[Dict],
    campaign_id: Any,
    recipient_id: Any,
) -> Dict:
    """
    Build the Cloud API payload for one template message.

    ``biz_opaque_callback_data`` is ``"<campaign_id>:<recipient_id>"``; Meta
    echoes it in status webhooks, which resolves ``unknown`` recipients.
    Raises ``ValueError`` (``ParamError`` for parameter problems) if the phone
    number or parameters are invalid.
    """
    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_wa_id(normalize_e164(contact.get("phone_e164") or "")),
        "type": "template",
        "template": {
            "name": template["name"],
            "language": {"code": template["language"]},
            "components": build_components(template, params),
        },
        "biz_opaque_callback_data": f"{campaign_id}:{recipient_id}",
    }


# Eligibility -----------------------------------------------------------


def check_eligibility(
    contact: Dict,
    template: Optional[Dict],
    now: datetime,
    params: Optional[Dict] = None,
) -> Tuple[bool, str]:
    """
    The send gate. Returns ``(True, "")`` or ``(False, reason)``.

    Reasons: ``template_missing``, ``language_missing``, ``template_paused``,
    ``template_not_approved``, ``template_category_unknown``, ``suppressed``,
    ``not_opted_in``, ``not_opted_in_category``, ``marketing_blocked``,
    ``us_marketing_blocked``, ``invalid_phone`` and ``bad_params: <detail>``.
    """
    if not template:
        return False, "template_missing"
    if not template.get("language"):
        return False, "language_missing"
    category = _template_category(template)
    if category not in CATEGORIES:
        return False, "template_category_unknown"

    now = as_utc(now)
    if category == CATEGORY_MARKETING:
        blocked_until = contact.get("marketing_blocked_until")
        if blocked_until is not None and as_utc(blocked_until) > now:
            return False, "marketing_blocked"
    # marketing_blocked_until was judged against ``now`` above.
    if is_suppressed({**contact, "marketing_blocked_until": None}, category):
        return False, "suppressed"
    opt_in = contact.get("opt_in") or {}
    if opt_in.get("status") != OPT_IN_OPTED_IN:
        return False, "not_opted_in"
    consented = {str(c).lower() for c in opt_in.get("categories") or []}
    if category not in consented:
        return False, "not_opted_in_category"

    try:
        phone = normalize_e164(contact.get("phone_e164") or "")
    except ValueError:
        return False, "invalid_phone"
    if (
        category == CATEGORY_MARKETING
        and settings.BLOCK_MARKETING_TO_US_NUMBERS
        and phone.startswith("+1")
    ):
        return False, "us_marketing_blocked"

    status = str(template.get("status") or "").upper()
    if status == "PAUSED":
        return False, "template_paused"
    if status != "APPROVED":
        return False, "template_not_approved"
    try:
        build_components(template, params)
    except ParamError as exc:
        return False, f"bad_params: {exc}"
    return True, ""


# Send ------------------------------------------------------------------


def _error_dict(exc: WhatsAppAPIError, kind: str) -> Dict[str, Any]:
    error = exc.error or {}
    details = (error.get("error_data") or {}).get("details") or error.get("message")
    return {
        "code": exc.code,
        "title": str(error.get("error_user_title") or error.get("type") or "")[
            :_ERROR_TEXT_LIMIT
        ],
        "details": str(details or "")[:_ERROR_TEXT_LIMIT],
        "kind": kind,
    }


async def _persist_sending(
    client_ref: str,
    payload: Dict,
    template: Dict,
    campaign_id: str,
    recipient_id: str,
    attempt: int,
    now: datetime,
) -> None:
    await Database.collection(COL_MESSAGES).update_one(
        {"client_ref": client_ref},
        {
            "$set": {
                "direction": DIRECTION_OUTBOUND,
                "to": payload["to"],
                "template": {
                    "name": template["name"],
                    "language": template["language"],
                    "category": _template_category(template),
                },
                "campaign_id": campaign_id,
                "recipient_id": recipient_id,
                "send_state": "sending",
                "counts_toward_limit": True,
                "sent_at": now,
                "attempts": attempt,
                "updated_at": now,
            },
            "$setOnInsert": {
                "created_at": now,
                "status_history": [],
                "errors": [],
            },
        },
        upsert=True,
    )


async def _touch_contact(
    contact: Dict, now: datetime, extra: Optional[Dict] = None
) -> None:
    """Stamp ``last_outbound_at`` (used for per-recipient pacing) on the contact."""
    if contact.get("_id") is None:
        return
    fields = {"last_outbound_at": now, "updated_at": now, **(extra or {})}
    await Database.collection(COL_CONTACTS).update_one(
        {"_id": contact["_id"]}, {"$set": fields}
    )


async def _record_accepted(
    client_ref: str,
    wamid: str,
    message_status: Optional[str],
    contact: Dict,
    now: datetime,
) -> None:
    """Write the wamid and accepted status to the outbound message document."""
    await Database.collection(COL_MESSAGES).update_one(
        {"client_ref": client_ref},
        {
            "$set": {
                "wamid": wamid,
                "status": MSG_ACCEPTED,
                "send_state": "accepted",
                "meta_message_status": message_status,
                "updated_at": now,
            },
            "$push": {"status_history": {
                "status": MSG_ACCEPTED,
                "timestamp": None,
                "received_at": now,
                "applied": True,
            }},
        },
    )
    await _touch_contact(contact, now, {"last_campaign_wamid": wamid})


async def _record_not_sent(
    client_ref: str,
    send_state: str,
    error: Optional[Dict],
    now: datetime,
    counts: bool,
    final: bool = False,
) -> None:
    """Record an attempt that did not produce a message (or an unknown one)."""
    update: Dict[str, Any] = {
        "$set": {
            "send_state": send_state,
            "counts_toward_limit": counts,
            "updated_at": now,
        }
    }
    if final:
        update["$set"]["status"] = MSG_FAILED
    if error:
        update["$push"] = {"errors": {**error, "at": now}}
    await Database.collection(COL_MESSAGES).update_one(
        {"client_ref": client_ref}, update
    )


async def _count_undeliverable(contact: Dict) -> int:
    updated = await Database.collection(COL_CONTACTS).find_one_and_update(
        {"_id": contact["_id"]},
        {"$inc": {"undeliverable_count": 1}},
        return_document=ReturnDocument.AFTER,
    )
    return int((updated or {}).get("undeliverable_count", 0))


async def _set_template_status(template: Dict, status: str) -> None:
    await Database.collection(COL_TEMPLATES).update_one(
        {"name": template["name"], "language": template["language"]},
        {"$set": {"status": status, "updated_at": utcnow()}},
    )


async def _handle_api_error(
    exc: WhatsAppAPIError,
    contact: Dict,
    template: Dict,
    client_ref: str,
    attempt: int,
    now: datetime,
) -> SendOutcome:
    """Turn a Meta error response into an outcome and apply its side effects."""
    cls = meta_errors.classify_meta_error(exc.code, exc.status, exc.subcode)
    error = _error_dict(exc, cls.kind)
    logger.warning(
        "Template send rejected: code=%s kind=%s to=%s",
        exc.code, cls.kind, mask_phone(contact.get("phone_e164") or ""),
    )
    kind = cls.kind
    outcome = SendOutcome(FAILED, error=error, resync_templates=cls.resync_templates)
    send_state = "failed"
    final = True

    if kind == meta_errors.THROTTLE:
        wait = max(cls.defer_seconds, exc.retry_after or 0, backoff_seconds(attempt))
        outcome = SendOutcome(
            DEFERRED, error=error, retry_at=now + timedelta(seconds=wait),
            reason="throttled",
        )
        send_state, final = "deferred", False
    elif kind == meta_errors.DEFER_24H:
        until = now + timedelta(seconds=max(cls.defer_seconds, DAY_SECONDS))
        if contact.get("_id") is not None:
            await set_marketing_block(contact["_id"], until)
        if attempt < MAX_DEFER_24H_ATTEMPTS:
            outcome = SendOutcome(
                DEFERRED, error=error, retry_at=until, reason="marketing_limit"
            )
            send_state, final = "deferred", False
    elif kind == meta_errors.OPT_OUT:
        if contact.get("_id") is not None:
            await suppress_contact(
                contact["_id"], f"meta_{exc.code}", OPT_OUT_SCOPE_MARKETING, "send_error"
            )
    elif kind == meta_errors.UNDELIVERABLE:
        if contact.get("_id") is not None:
            count = await _count_undeliverable(contact)
            if count >= UNDELIVERABLE_SUPPRESS_AFTER:
                await suppress_contact(
                    contact["_id"], f"meta_{exc.code}_repeated", "all", "send_error"
                )
    elif cls.pause_all:
        await open_circuit(f"meta_error_{exc.code or exc.status}", exc.code)
        outcome = SendOutcome(REQUEUE, error=error, retry_at=now, reason="circuit_open")
        send_state, final = "requeued", False
    elif kind == meta_errors.TEMPLATE_PAUSED:
        await _set_template_status(template, "PAUSED")
        outcome = SendOutcome(
            DEFERRED, error=error, reason="template_paused",
            retry_at=now + timedelta(seconds=PAUSED_TEMPLATE_RETRY_SECONDS),
            resync_templates=cls.resync_templates,
        )
        send_state, final = "deferred", False
    elif kind == meta_errors.TEMPLATE_DISABLED:
        await _set_template_status(template, "DISABLED")
    elif kind == meta_errors.TRANSIENT:
        # A 5xx may have been processed. Never resend without evidence.
        outcome = SendOutcome(UNKNOWN, error=error, reason="server_error")
        send_state, final = "unknown", False

    if cls.alert and not cls.pause_all:
        await send_alert(
            "warning",
            "WhatsApp template send error",
            f"code={exc.code} kind={kind} template={template.get('name')}",
        )
    # An unknown outcome may have produced a message, so it keeps counting.
    counts = outcome.result == UNKNOWN
    if counts:
        await _touch_contact(contact, now)
    await _record_not_sent(client_ref, send_state, error, now, counts, final=final)
    return outcome


async def send_template_message(
    contact: Dict,
    template: Dict,
    params: Optional[Dict],
    campaign_id: Any,
    recipient_id: Any,
    *,
    whatsapp: Optional[WhatsAppService] = None,
    before_send: Optional[BeforeSend] = None,
    attempt: int = 1,
    now: Optional[datetime] = None,
) -> SendOutcome:
    """
    Send one template message and return what happened.

    ``before_send`` runs after the outbound document is written and just
    before the HTTP call. The campaign worker uses it to stamp
    ``send_started_at``. If it returns False the message is not sent
    (``ABORTED``).
    """
    now = as_utc(now or utcnow())
    campaign_id, recipient_id = str(campaign_id), str(recipient_id)
    client_ref = f"{campaign_id}:{recipient_id}"

    ok, reason = check_eligibility(contact, template, now, params)
    if not ok:
        if reason == "marketing_blocked":
            return SendOutcome(
                DEFERRED, reason=reason,
                retry_at=as_utc(contact["marketing_blocked_until"]),
            )
        if reason == "template_paused":
            return SendOutcome(
                DEFERRED, reason=reason,
                retry_at=now + timedelta(seconds=PAUSED_TEMPLATE_RETRY_SECONDS),
            )
        return SendOutcome(SKIPPED, reason=reason)

    existing = await Database.collection(COL_MESSAGES).find_one(
        {"client_ref": client_ref}
    )
    if existing and existing.get("wamid"):
        # Already accepted by Meta. Never send twice.
        return SendOutcome(ACCEPTED, wamid=existing["wamid"], reason="already_sent")

    try:
        payload = build_template_payload(
            contact, template, params, campaign_id, recipient_id
        )
    except ValueError as exc:
        error = {"code": None, "title": "payload_build_failed",
                 "details": str(exc)[:_ERROR_TEXT_LIMIT],
                 "kind": meta_errors.BUILDER_BUG}
        return SendOutcome(FAILED, error=error, reason="payload_build_failed")

    await _persist_sending(
        client_ref, payload, template, campaign_id, recipient_id, attempt, now
    )
    if before_send is not None and not await before_send():
        await _record_not_sent(client_ref, "aborted", None, now, counts=False)
        return SendOutcome(ABORTED, reason="lease_lost")

    service = whatsapp or WhatsAppService()
    owned = whatsapp is None
    try:
        try:
            response = await service.post_message(payload)
        except WhatsAppAPIError as exc:
            return await _handle_api_error(
                exc, contact, template, client_ref, attempt, now
            )
        except aiohttp.ClientConnectorError as exc:
            # The connection was never made, so nothing was sent.
            logger.warning("Template send not attempted: %s", type(exc).__name__)
            retry_at = now + timedelta(seconds=backoff_seconds(attempt))
            await _record_not_sent(client_ref, "deferred", None, now, counts=False)
            return SendOutcome(DEFERRED, reason="connection_failed", retry_at=retry_at)
        except Exception as exc:
            # The request may have reached Meta. Do not retry; wait for a webhook.
            logger.error("Template send outcome unknown: %s", type(exc).__name__)
            error = {"code": None, "title": type(exc).__name__,
                     "details": "no response", "kind": "SEND_UNKNOWN"}
            await _touch_contact(contact, now)
            await _record_not_sent(client_ref, "unknown", error, now, counts=True)
            return SendOutcome(UNKNOWN, error=error, reason="no_response")
    finally:
        if owned:
            await service.close()

    messages = (response or {}).get("messages") if isinstance(response, dict) else None
    wamid = messages[0].get("id") if messages and isinstance(messages[0], dict) else None
    if not wamid:
        error = {"code": None, "title": "missing_wamid",
                 "details": "accepted response without a message id",
                 "kind": "SEND_UNKNOWN"}
        await _touch_contact(contact, now)
        await _record_not_sent(client_ref, "unknown", error, now, counts=True)
        return SendOutcome(UNKNOWN, error=error, reason="missing_wamid")
    message_status = messages[0].get("message_status")
    await _record_accepted(client_ref, wamid, message_status, contact, utcnow())
    return SendOutcome(ACCEPTED, wamid=wamid, message_status=message_status)
