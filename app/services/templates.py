"""
Template management.

Creates, syncs, inspects and deletes WhatsApp message templates through the
Graph API, keeps a local copy in the ``templates`` collection (unique on
``(name, language)``), and applies template status and quality webhooks.

v1 scope (change ``SUPPORTED_COMPONENTS`` to widen it): a body, an optional text
or image header, and quick-reply or URL buttons. Anything else is rejected by
``create_template`` with a ``TemplateValidationError`` before Meta is called.
"""
import asyncio
import mimetypes
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

from app.config import settings
from app.models.schemas import COL_TEMPLATES
from app.services.alerts import send_alert
from app.services.database import Database
from app.services.whatsapp import WhatsAppService
from app.utils.clock import utcnow
from app.utils.logger import logger

# Component type -> supported variants. Single place to widen the v1 scope.
SUPPORTED_COMPONENTS: Dict[str, Tuple[str, ...]] = {
    "BODY": (),
    "HEADER": ("TEXT", "IMAGE"),
    "BUTTONS": ("QUICK_REPLY", "URL"),
}
SUPPORTED_CATEGORIES = ("MARKETING", "UTILITY")

PARAMETER_POSITIONAL = "POSITIONAL"
PARAMETER_NAMED = "NAMED"

# Statuses that need an operator's attention.
ALERT_STATUSES = {"PAUSED": "warning", "DISABLED": "error", "REJECTED": "warning"}

TEMPLATE_FIELDS = (
    "id,name,language,status,category,parameter_format,components,"
    "quality_score,rejected_reason,last_updated_time"
)

_NAME_RE = re.compile(r"^[a-z0-9_]{1,512}$")
_LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(_[A-Za-z]{2,4})?$")
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}")
_POSITIONAL_NAME_RE = re.compile(r"^[0-9]+$")
_NAMED_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

_MAX_BODY = 1024
_MAX_HEADER_TEXT = 60
_MAX_BUTTON_TEXT = 25
_MAX_BUTTONS = 10
_MAX_URL = 2000
_MAX_PAGES = 100
_MAX_HEADER_IMAGE_BYTES = 5 * 1024 * 1024
_IMAGE_TYPES = {"image/jpeg", "image/png"}

# Webhook status events that set the stored status.
_EVENT_STATUS = {
    "APPROVED": "APPROVED",
    "REINSTATED": "APPROVED",
    "REJECTED": "REJECTED",
    "DISABLED": "DISABLED",
    "PAUSED": "PAUSED",
    "PENDING": "PENDING",
    "IN_APPEAL": "IN_APPEAL",
    "ARCHIVED": "ARCHIVED",
    "DELETED": "DELETED",
    "PENDING_DELETION": "PENDING_DELETION",
    "LIMIT_EXCEEDED": "LIMIT_EXCEEDED",
}


class TemplateValidationError(ValueError):
    """A template spec Meta would reject, or that v1 does not support."""


# --- helpers -------------------------------------------------------------


def normalize_language(code: str) -> str:
    """Webhooks say ``en-US`` while the API says ``en_US``; store the latter."""
    return (code or "").strip().replace("-", "_")


def extract_variables(text: str) -> List[str]:
    """Placeholder names in ``text``, in order of first appearance."""
    names: List[str] = []
    for match in _PLACEHOLDER_RE.finditer(text or ""):
        name = match.group(1)
        if name not in names:
            names.append(name)
    return names


def _parameter_format(names: List[str]) -> str:
    """POSITIONAL or NAMED for a list of placeholder names (validates them)."""
    if not names:
        return PARAMETER_POSITIONAL
    if all(_POSITIONAL_NAME_RE.match(n) for n in names):
        expected = [str(i) for i in range(1, len(names) + 1)]
        if names != expected:
            raise TemplateValidationError(
                "Positional placeholders must be {{1}}, {{2}}, ... in order, "
                f"got {names}"
            )
        return PARAMETER_POSITIONAL
    if all(_NAMED_NAME_RE.match(n) for n in names):
        return PARAMETER_NAMED
    raise TemplateValidationError(
        "Placeholders must be all positional ({{1}}) or all named "
        "(lowercase letters, digits and underscores, starting with a letter), "
        f"got {names}"
    )


def _text(value: Any, label: str, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TemplateValidationError(f"{label} must be a non-empty string")
    if len(value) > max_len:
        raise TemplateValidationError(f"{label} is longer than {max_len} characters")
    return value


def _example_values(
    example: Any, key: str, named_key: str, names: List[str], label: str
) -> Dict[str, Any]:
    """Validate Meta-format example values for ``names`` and return them."""
    if not isinstance(example, dict):
        raise TemplateValidationError(
            f"{label} has variables {names}, so example values are required "
            f"(example.{key} or example.{named_key})"
        )
    if _parameter_format(names) == PARAMETER_POSITIONAL:
        rows = example.get(key)
        # Meta wants body_text as [[...]] and header_text as [...].
        values = rows[0] if key == "body_text" and rows else rows
        if (
            not isinstance(values, list)
            or len(values) != len(names)
            or not all(isinstance(v, str) and v.strip() for v in values)
        ):
            raise TemplateValidationError(
                f"{label} needs exactly {len(names)} non-empty example value(s) "
                f"in example.{key}"
            )
        return {key: [list(values)] if key == "body_text" else list(values)}
    rows = example.get(named_key)
    given = {}
    if isinstance(rows, list):
        for row in rows:
            if (
                isinstance(row, dict)
                and isinstance(row.get("example"), str)
                and row["example"].strip()
            ):
                given[row.get("param_name")] = row["example"]
    if sorted(given) != sorted(names):
        raise TemplateValidationError(
            f"{label} needs a non-empty example for each named variable {names} "
            f"in example.{named_key} (param_name and example)"
        )
    return {named_key: [{"param_name": n, "example": given[n]} for n in names]}


# --- spec validation -----------------------------------------------------


def build_template_request(spec: Dict[str, Any]) -> Dict[str, Any]:
    """
    Validate a template spec and return the body for ``POST /{waba}/message_templates``.

    ``spec`` uses Meta's shape: ``name``, ``language``, ``category`` and a list of
    ``components``. Raises ``TemplateValidationError`` with a specific message.
    """
    if not isinstance(spec, dict):
        raise TemplateValidationError("Template spec must be an object")
    name = spec.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise TemplateValidationError(
            "Template name must be 1 to 512 characters of lowercase letters, "
            f"digits and underscores, got {name!r}"
        )
    language = normalize_language(spec.get("language") or settings.DEFAULT_TEMPLATE_LANGUAGE)
    if not _LANGUAGE_RE.match(language):
        raise TemplateValidationError(
            f"Language must look like 'en' or 'en_US', got {language!r}"
        )
    category = str(spec.get("category") or "").upper()
    if category == "AUTHENTICATION":
        raise TemplateValidationError(
            "AUTHENTICATION templates are not supported in v1 (they need the "
            "one-time-password components). Use MARKETING or UTILITY."
        )
    if category not in SUPPORTED_CATEGORIES:
        raise TemplateValidationError(
            f"Category must be one of {', '.join(SUPPORTED_CATEGORIES)}, got {spec.get('category')!r}"
        )

    components = spec.get("components")
    if not isinstance(components, list) or not components:
        raise TemplateValidationError("Template needs a non-empty components list")
    by_type: Dict[str, Dict[str, Any]] = {}
    unsupported: List[str] = []
    for component in components:
        ctype = str(component.get("type", "")).upper() if isinstance(component, dict) else ""
        if ctype not in SUPPORTED_COMPONENTS:
            unsupported.append(ctype or repr(component))
        elif ctype in by_type:
            raise TemplateValidationError(f"Only one {ctype} component is allowed")
        else:
            by_type[ctype] = component
    if unsupported:
        raise TemplateValidationError(
            f"Unsupported template component(s): {', '.join(unsupported)}. "
            f"Supported in v1: {_supported_summary()}."
        )
    if "BODY" not in by_type:
        raise TemplateValidationError("Template needs a BODY component")

    built: List[Dict[str, Any]] = []
    header_names: List[str] = []
    if "HEADER" in by_type:
        header, header_names = _build_header(by_type["HEADER"])
        built.append(header)
    body, body_names = _build_body(by_type["BODY"])
    built.append(body)
    if "BUTTONS" in by_type:
        built.append(_build_buttons(by_type["BUTTONS"]))

    formats = {_parameter_format(n) for n in (header_names, body_names) if n}
    if len(formats) > 1:
        raise TemplateValidationError(
            "Header and body must use the same placeholder style (positional or named)"
        )
    fmt = formats.pop() if formats else PARAMETER_POSITIONAL
    requested = spec.get("parameter_format")
    if requested and str(requested).upper() != fmt:
        raise TemplateValidationError(
            f"parameter_format {requested!r} does not match the placeholders (found {fmt})"
        )
    return {
        "name": name,
        "language": language,
        "category": category,
        "parameter_format": fmt,
        "components": built,
    }


def _supported_summary() -> str:
    parts = []
    for ctype, variants in SUPPORTED_COMPONENTS.items():
        parts.append(f"{ctype} ({', '.join(variants)})" if variants else ctype)
    return ", ".join(parts)


def _build_body(component: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    text = _text(component.get("text"), "Body text", _MAX_BODY)
    names = extract_variables(text)
    body: Dict[str, Any] = {"type": "BODY", "text": text}
    if names:
        body["example"] = _example_values(
            component.get("example"), "body_text", "body_text_named_params", names, "Body"
        )
    return body, names


def _build_header(component: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    fmt = str(component.get("format", "")).upper()
    if fmt not in SUPPORTED_COMPONENTS["HEADER"]:
        raise TemplateValidationError(
            f"Unsupported header format {component.get('format')!r}. "
            f"Supported in v1: {', '.join(SUPPORTED_COMPONENTS['HEADER'])}."
        )
    if fmt == "IMAGE":
        example = component.get("example")
        handles = example.get("header_handle") if isinstance(example, dict) else None
        if (
            not isinstance(handles, list)
            or len(handles) != 1
            or not isinstance(handles[0], str)
            or not handles[0].strip()
        ):
            raise TemplateValidationError(
                "Image header needs example.header_handle with one uploaded media "
                "handle (see upload_header_media)"
            )
        return {
            "type": "HEADER",
            "format": "IMAGE",
            "example": {"header_handle": [handles[0]]},
        }, []
    text = _text(component.get("text"), "Header text", _MAX_HEADER_TEXT)
    names = extract_variables(text)
    if len(names) > 1:
        raise TemplateValidationError("Header text allows at most one variable")
    header: Dict[str, Any] = {"type": "HEADER", "format": "TEXT", "text": text}
    if names:
        header["example"] = _example_values(
            component.get("example"), "header_text", "header_text_named_params", names, "Header"
        )
    return header, names


def _build_buttons(component: Dict[str, Any]) -> Dict[str, Any]:
    buttons = component.get("buttons")
    if not isinstance(buttons, list) or not buttons:
        raise TemplateValidationError("BUTTONS component needs a non-empty buttons list")
    if len(buttons) > _MAX_BUTTONS:
        raise TemplateValidationError(f"At most {_MAX_BUTTONS} buttons are allowed")
    built = []
    for button in buttons:
        btype = str(button.get("type", "")).upper() if isinstance(button, dict) else ""
        if btype not in SUPPORTED_COMPONENTS["BUTTONS"]:
            raise TemplateValidationError(
                f"Unsupported button type {btype or repr(button)}. "
                f"Supported in v1: {', '.join(SUPPORTED_COMPONENTS['BUTTONS'])}."
            )
        entry: Dict[str, Any] = {
            "type": btype,
            "text": _text(button.get("text"), "Button text", _MAX_BUTTON_TEXT),
        }
        if btype == "URL":
            entry.update(_build_url_button(button))
        built.append(entry)
    return {"type": "BUTTONS", "buttons": built}


def _build_url_button(button: Dict[str, Any]) -> Dict[str, Any]:
    url = _text(button.get("url"), "Button url", _MAX_URL)
    if not url.startswith("https://"):
        raise TemplateValidationError("Button url must start with https://")
    names = extract_variables(url)
    if not names:
        return {"url": url}
    if names != ["1"] or not url.endswith("{{1}}"):
        raise TemplateValidationError(
            "A URL button allows one variable, {{1}}, at the end of the url"
        )
    example = button.get("example")
    if (
        not isinstance(example, list)
        or len(example) != 1
        or not isinstance(example[0], str)
        or not example[0].startswith("https://")
    ):
        raise TemplateValidationError(
            "A URL button with {{1}} needs example: [one full https:// url]"
        )
    return {"url": url, "example": [example[0]]}


# --- service plumbing -----------------------------------------------------


@asynccontextmanager
async def _service_scope(service: Optional[WhatsAppService]):
    """Use the given client, or open one for the call and close it after."""
    if service is not None:
        yield service
        return
    own = WhatsAppService()
    try:
        yield own
    finally:
        await own.close()


async def graph_paginate(
    service: WhatsAppService, path: str, params: Optional[dict] = None
) -> List[dict]:
    """GET every page of a Graph edge and return the combined ``data`` items."""
    query = dict(params or {})
    items: List[dict] = []
    for _ in range(_MAX_PAGES):
        page = await service.graph_get(path, query)
        if not isinstance(page, dict):
            break
        items.extend(page.get("data") or [])
        paging = page.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        if not paging.get("next") or not after:
            break
        query["after"] = after
    else:
        logger.warning("Graph pagination stopped after %s pages", _MAX_PAGES)
    return items


async def fetch_remote_templates(
    service: WhatsAppService, name: Optional[str] = None
) -> List[dict]:
    """Every template of the WABA (optionally one name) as Meta lists them."""
    params: Dict[str, Any] = {"fields": TEMPLATE_FIELDS, "limit": 100}
    if name:
        params["name"] = name
    return await graph_paginate(
        service, f"{settings.WHATSAPP_BUSINESS_ACCOUNT_ID}/message_templates", params
    )


# --- local copy ------------------------------------------------------------


def _describe_components(components: List[dict]) -> Dict[str, Any]:
    """Variables per component, so the sender can build the parameters."""
    body_vars: List[str] = []
    header_format = None
    header_vars: List[str] = []
    buttons: List[Dict[str, Any]] = []
    for comp in components or []:
        ctype = str(comp.get("type", "")).upper()
        if ctype == "BODY":
            body_vars = extract_variables(comp.get("text", ""))
        elif ctype == "HEADER":
            header_format = str(comp.get("format", "")).upper() or None
            header_vars = extract_variables(comp.get("text", ""))
        elif ctype == "BUTTONS":
            for index, button in enumerate(comp.get("buttons") or []):
                buttons.append(
                    {
                        "index": index,
                        "type": str(button.get("type", "")).upper(),
                        "text": button.get("text"),
                        "variables": extract_variables(button.get("url", "")),
                    }
                )
    return {
        "variables": body_vars,
        "header_format": header_format,
        "header_variables": header_vars,
        "buttons": buttons,
    }


def _template_fields(item: Dict[str, Any]) -> Dict[str, Any]:
    """Local template fields from a Meta template object (list or create)."""
    components = item.get("components") or []
    described = _describe_components(components)
    names = described["variables"] + described["header_variables"]
    fmt = str(item.get("parameter_format") or "").upper()
    if not fmt:
        fmt = (
            PARAMETER_POSITIONAL
            if all(_POSITIONAL_NAME_RE.match(n) for n in names)
            else PARAMETER_NAMED
        )
    quality = item.get("quality_score")
    fields: Dict[str, Any] = {
        "status": str(item.get("status") or "").upper() or None,
        "category": str(item.get("category") or "").lower() or None,
        "parameter_format": fmt,
        "components": components,
        **described,
    }
    if item.get("id") is not None:
        fields["template_id"] = str(item["id"])
    if isinstance(quality, dict) and quality.get("score"):
        fields["quality"] = str(quality["score"]).upper()
    if "rejected_reason" in item:
        reason = item.get("rejected_reason")
        fields["rejected_reason"] = None if reason in (None, "NONE") else reason
    return {k: v for k, v in fields.items() if v is not None or k == "rejected_reason"}


async def _store(
    name: str, language: str, fields: Dict[str, Any], now=None
) -> Optional[str]:
    """Upsert one template by (name, language). Returns the previous status."""
    now = now or utcnow()
    collection = Database.collection(COL_TEMPLATES)
    key = {"name": name, "language": language}
    previous = await collection.find_one(key)
    await collection.update_one(
        key,
        {
            "$set": {**fields, "updated_at": now},
            "$setOnInsert": {"created_at": now},
        },
        upsert=True,
    )
    return previous.get("status") if previous else None


async def _alert_if_needed(
    name: str, language: str, status: Optional[str], previous: Optional[str], detail: str = ""
) -> None:
    if status in ALERT_STATUSES and status != previous:
        await send_alert(
            ALERT_STATUSES[status],
            f"WhatsApp template {status}",
            f"{name} ({language}) {detail}".strip(),
        )


# --- public API ------------------------------------------------------------


async def sync_templates(service: Optional[WhatsAppService] = None) -> Dict[str, int]:
    """
    Pull every template of the WABA and upsert it by ``(name, language)``.

    Local templates that Meta no longer lists are marked ``DELETED``.
    Returns ``{"synced": n, "marked_deleted": m}``.
    """
    async with _service_scope(service) as client:
        remote = await fetch_remote_templates(client)
    now = utcnow()
    seen = set()
    for item in remote:
        name = item.get("name")
        language = normalize_language(item.get("language", ""))
        if not name or not language:
            continue
        seen.add((name, language))
        fields = _template_fields(item)
        fields["last_synced_at"] = now
        previous = await _store(name, language, fields, now)
        await _alert_if_needed(
            name, language, fields.get("status"), previous, fields.get("rejected_reason") or ""
        )
    collection = Database.collection(COL_TEMPLATES)
    marked = 0
    async for doc in collection.find({"status": {"$ne": "DELETED"}}):
        if (doc["name"], doc["language"]) not in seen:
            await collection.update_one(
                {"_id": doc["_id"]},
                {"$set": {"status": "DELETED", "updated_at": now, "last_synced_at": now}},
            )
            marked += 1
    logger.info("Synced %s templates, marked %s deleted", len(seen), marked)
    return {"synced": len(seen), "marked_deleted": marked}


async def create_template(
    spec: Dict[str, Any], service: Optional[WhatsAppService] = None
) -> Dict[str, Any]:
    """
    Validate ``spec``, submit it to Meta and store it locally as submitted.

    Raises ``TemplateValidationError`` (no Meta call) for unsupported or
    invalid specs and ``WhatsAppAPIError`` when Meta refuses it.
    """
    body = build_template_request(spec)
    async with _service_scope(service) as client:
        response = await client.graph_post(
            f"{settings.WHATSAPP_BUSINESS_ACCOUNT_ID}/message_templates", json=body
        )
    item = {
        "id": response.get("id"),
        "status": response.get("status") or "PENDING",
        "category": response.get("category") or body["category"],
        "parameter_format": body["parameter_format"],
        "components": body["components"],
    }
    fields = _template_fields(item)
    await _store(body["name"], body["language"], fields)
    logger.info("Submitted template %s (%s)", body["name"], body["language"])
    return {
        "name": body["name"],
        "language": body["language"],
        "template_id": fields.get("template_id"),
        "status": fields["status"],
        "category": fields["category"],
    }


async def upload_header_media(
    path: str, service: Optional[WhatsAppService] = None
) -> str:
    """
    Upload an image through the Resumable Upload API and return the handle for
    ``example.header_handle`` of an image header.
    """
    app_id = settings.WHATSAPP_APP_ID
    if not app_id:
        raise TemplateValidationError("WHATSAPP_APP_ID is required to upload header media")
    file = Path(path)
    mime = mimetypes.guess_type(file.name)[0]
    if mime not in _IMAGE_TYPES:
        raise TemplateValidationError("Header media must be a .jpg, .jpeg or .png image")
    content = await asyncio.to_thread(file.read_bytes)
    if not content or len(content) > _MAX_HEADER_IMAGE_BYTES:
        raise TemplateValidationError("Header image must be between 1 byte and 5 MB")
    query = urlencode(
        {"file_name": file.name, "file_length": len(content), "file_type": mime}
    )
    async with _service_scope(service) as client:
        session = await client.graph_post(f"{app_id}/uploads?{query}")
        session_id = session.get("id")
        if not session_id:
            raise TemplateValidationError("Meta did not return an upload session id")
        result = await client.graph_post(
            session_id,
            data=content,
            headers={"Authorization": f"OAuth {client.token}", "file_offset": "0"},
        )
    handle = result.get("h")
    if not handle:
        raise TemplateValidationError("Meta did not return a media handle")
    return handle


async def get_template_status(
    name: str,
    language: Optional[str] = None,
    service: Optional[WhatsAppService] = None,
) -> Optional[Dict[str, Any]]:
    """
    Ask Meta for one template, refresh the local copy and return its status.
    ``language`` defaults to ``DEFAULT_TEMPLATE_LANGUAGE``. None if Meta has no such template.
    """
    language = normalize_language(language or settings.DEFAULT_TEMPLATE_LANGUAGE)
    async with _service_scope(service) as client:
        remote = await fetch_remote_templates(client, name=name)
    for item in remote:
        if item.get("name") == name and normalize_language(item.get("language", "")) == language:
            fields = _template_fields(item)
            fields["last_synced_at"] = utcnow()
            previous = await _store(name, language, fields)
            await _alert_if_needed(
                name, language, fields.get("status"), previous, fields.get("rejected_reason") or ""
            )
            return {
                "name": name,
                "language": language,
                "template_id": fields.get("template_id"),
                "status": fields.get("status"),
                "category": fields.get("category"),
                "quality": fields.get("quality"),
                "rejected_reason": fields.get("rejected_reason"),
            }
    return None


async def delete_template(
    name: str,
    language: Optional[str] = None,
    service: Optional[WhatsAppService] = None,
) -> bool:
    """
    Delete a template at Meta (all languages, or one when ``language`` is given)
    and mark the local copy ``DELETED``. Returns whether Meta reported success.
    """
    params: Dict[str, Any] = {"name": name}
    language = normalize_language(language) if language else None
    async with _service_scope(service) as client:
        if language:
            template_id = await _template_id(client, name, language)
            if not template_id:
                raise TemplateValidationError(
                    f"Template {name} ({language}) was not found"
                )
            params["hsm_id"] = template_id
        response = await client.graph_delete(
            f"{settings.WHATSAPP_BUSINESS_ACCOUNT_ID}/message_templates", params
        )
    if not response.get("success"):
        return False
    query: Dict[str, Any] = {"name": name}
    if language:
        query["language"] = language
    await Database.collection(COL_TEMPLATES).update_many(
        query, {"$set": {"status": "DELETED", "updated_at": utcnow()}}
    )
    return True


async def _template_id(
    client: WhatsAppService, name: str, language: str
) -> Optional[str]:
    doc = await Database.collection(COL_TEMPLATES).find_one(
        {"name": name, "language": language}
    )
    if doc and doc.get("template_id"):
        return doc["template_id"]
    for item in await fetch_remote_templates(client, name=name):
        if normalize_language(item.get("language", "")) == language and item.get("id"):
            return str(item["id"])
    return None


# --- webhook events ----------------------------------------------------------


async def handle_template_event(field: str, value: Dict) -> None:
    """
    Apply a ``message_template_status_update`` or ``message_template_quality_update``
    change (``value`` is the change's value object) and alert when a template is
    PAUSED, DISABLED or REJECTED. Failures propagate so the event is retried.
    """
    if field == "message_template_status_update":
        await _handle_status_event(value or {})
    elif field == "message_template_quality_update":
        await _handle_quality_event(value or {})
    else:
        logger.warning("Ignoring unknown template event field %s", field)


def _event_key(value: Dict) -> Optional[Tuple[str, str]]:
    name = value.get("message_template_name")
    language = normalize_language(value.get("message_template_language") or "")
    if not name or not language:
        logger.warning("Template event without name or language ignored")
        return None
    return name, language


async def _handle_status_event(value: Dict) -> None:
    key = _event_key(value)
    if key is None:
        return
    name, language = key
    event = str(value.get("event") or "").upper()
    fields: Dict[str, Any] = {"last_event": event, "last_event_at": utcnow()}
    status = _EVENT_STATUS.get(event)
    if status:
        fields["status"] = status
    if event == "FLAGGED":
        fields["flagged"] = True
    elif event in ("REINSTATED", "APPROVED"):
        fields["flagged"] = False
    if value.get("message_template_id") is not None:
        fields["template_id"] = str(value["message_template_id"])
    if value.get("message_template_category"):
        fields["category"] = str(value["message_template_category"]).lower()
    reason = value.get("reason")
    if status == "REJECTED" or event == "DISABLED":
        fields["rejected_reason"] = None if reason in (None, "NONE") else reason
    for extra in ("rejection_info", "other_info", "disable_info"):
        if isinstance(value.get(extra), dict):
            fields[extra] = value[extra]
    previous = await _store(name, language, fields)
    logger.info("Template %s (%s) event %s", name, language, event)
    if status in ALERT_STATUSES:
        title = (value.get("other_info") or {}).get("title")
        detail = " ".join(
            part
            for part in (f"reason={reason}" if reason not in (None, "NONE") else "", title or "")
            if part
        )
        await send_alert(
            ALERT_STATUSES[status],
            f"WhatsApp template {status}",
            f"{name} ({language}) {detail}".strip(),
        )
    return None


async def _handle_quality_event(value: Dict) -> None:
    key = _event_key(value)
    if key is None:
        return
    name, language = key
    fields: Dict[str, Any] = {
        "quality": str(value.get("new_quality_score") or "UNKNOWN").upper(),
        "previous_quality": str(value.get("previous_quality_score") or "").upper() or None,
        "quality_updated_at": utcnow(),
    }
    if value.get("message_template_id") is not None:
        fields["template_id"] = str(value["message_template_id"])
    await _store(name, language, fields)
    logger.info("Template %s (%s) quality %s", name, language, fields["quality"])
