"""
Operator actions shared by the admin REST API and the CLI.

Both interfaces call these functions, so a rule (for example the test-send
allowlist) is enforced in one place.
"""
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.config import settings
from app.services import campaigns
from app.services.whatsapp import WhatsAppService
from app.utils.logger import logger
from app.utils.phone import normalize_e164, to_wa_id
from app.utils.privacy import mask_phone

LAUNCHABLE_STATES = (
    campaigns.CAMPAIGN_DRAFT,
    campaigns.CAMPAIGN_PAUSED,
    campaigns.CAMPAIGN_SCHEDULED,
)

REASON_DISABLED = "outbound_disabled"
REASON_NOT_ALLOWLISTED = "not_allowlisted"
REASON_INVALID_PHONE = "invalid_phone"


class SendRefused(Exception):
    """A test send was refused before any request to Meta. ``reason`` is a code."""

    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)


def allowlisted_numbers() -> set:
    """Normalized E.164 numbers from TEST_SEND_ALLOWLIST. Invalid entries are ignored."""
    allowed = set()
    for item in settings.TEST_SEND_ALLOWLIST.split(","):
        if not item.strip():
            continue
        try:
            allowed.add(normalize_e164(item, settings.DEFAULT_COUNTRY_CODE))
        except ValueError:
            logger.warning("Ignoring an invalid TEST_SEND_ALLOWLIST entry")
    return allowed


async def send_test_template(
    to: str,
    template_name: str,
    language: str,
    params: Optional[List[str]] = None,
    service: Optional[WhatsAppService] = None,
) -> Dict[str, Any]:
    """
    Send one template message to a number on TEST_SEND_ALLOWLIST.

    ``params`` fill the body variables in order. The send is not tied to a
    campaign or contact, so it skips the opt-in gate and is not stored; the
    allowlist is what limits it to numbers the operator controls.
    Raises ``SendRefused`` when OUTBOUND_ENABLED is false or the number is not
    allowlisted, and ``WhatsAppAPIError`` when Meta rejects the request.
    """
    if not settings.OUTBOUND_ENABLED:
        raise SendRefused(
            REASON_DISABLED, "OUTBOUND_ENABLED is false, outbound sending is off"
        )
    try:
        e164 = normalize_e164(to, settings.DEFAULT_COUNTRY_CODE)
    except ValueError as exc:
        raise SendRefused(REASON_INVALID_PHONE, str(exc)) from exc
    if e164 not in allowlisted_numbers():
        raise SendRefused(
            REASON_NOT_ALLOWLISTED, "Number is not in TEST_SEND_ALLOWLIST"
        )
    components = None
    if params:
        components = [
            {
                "type": "body",
                "parameters": [{"type": "text", "text": str(p)} for p in params],
            }
        ]
    client = service or WhatsAppService()
    try:
        response = await client.send_template(
            to_wa_id(e164), template_name, language or settings.DEFAULT_TEMPLATE_LANGUAGE,
            components,
        )
    finally:
        if service is None:
            await client.close()
    messages = response.get("messages") if isinstance(response, dict) else None
    wamid = messages[0].get("id") if messages and isinstance(messages[0], dict) else None
    logger.info("Test template sent to %s", mask_phone(e164))
    return {"wamid": wamid, "to": mask_phone(e164)}


def _as_datetime(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("schedule_at must be an ISO 8601 date and time") from exc


async def create_campaign_from_spec(spec: Dict[str, Any], created_by: str) -> Dict:
    """Create a draft campaign from ``name``, ``template_name`` and optional fields."""
    for key in ("name", "template_name"):
        if not str(spec.get(key) or "").strip():
            raise ValueError(f"Campaign spec needs {key}")
    return await campaigns.create_campaign(
        name=spec["name"],
        template_name=spec["template_name"],
        default_language=spec.get("default_language"),
        schedule_at=_as_datetime(spec.get("schedule_at")),
        param_map=spec.get("param_map"),
        audience=spec.get("audience"),
        created_by=created_by,
    )


async def launch_campaign(campaign_id: Any) -> Dict[str, Any]:
    """
    Queue the audience, then start (or resume) the campaign.

    Recipients are queued before the status changes, so the worker never sees
    a running campaign without recipients and marks it done. Queueing is
    idempotent, so resuming a paused campaign adds only new contacts.
    """
    campaign = await campaigns.get_campaign(campaign_id)
    if campaign is None:
        raise ValueError("Campaign not found")
    if campaign["status"] not in LAUNCHABLE_STATES:
        raise ValueError(f"Cannot start a {campaign['status']} campaign")
    queued = await campaigns.enqueue_audience(campaign_id)
    status = await campaigns.start_campaign(campaign_id)
    return {"status": status, **queued}
