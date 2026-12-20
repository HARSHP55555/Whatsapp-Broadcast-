"""
Admin REST API (/admin)

Operator endpoints for templates, contacts, campaigns and test sends. Every
route needs the ``X-API-Key`` header to match ADMIN_API_KEY. While that
setting is empty the whole router answers 503, so a missing key can never
leave it open.
"""
import asyncio
import hmac
from datetime import datetime
from typing import Any, Dict, List, Optional

import aiohttp
from bson import ObjectId
from fastapi import APIRouter, Depends, File, Header, HTTPException, UploadFile
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from app.config import settings
from app.models.schemas import COL_TEMPLATES
from app.services import admin_actions, campaigns, contacts, reporting, templates
from app.services.database import Database
from app.services.templates import TemplateValidationError
from app.services.whatsapp import WhatsAppAPIError
from app.utils.logger import logger

MAX_CSV_BYTES = 5 * 1024 * 1024
MAX_TEMPLATES_LISTED = 500


async def require_api_key(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> None:
    """503 while ADMIN_API_KEY is unset, 401 unless the header matches it."""
    expected = settings.ADMIN_API_KEY
    if not expected:
        raise HTTPException(status_code=503, detail="Admin API is not configured")
    if not x_api_key or not hmac.compare_digest(
        x_api_key.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


router = APIRouter(dependencies=[Depends(require_api_key)])


class CampaignIn(BaseModel):
    name: str
    template_name: str
    default_language: Optional[str] = None
    schedule_at: Optional[datetime] = None
    param_map: Dict[str, Any] = Field(default_factory=dict)
    audience: Dict[str, Any] = Field(default_factory=dict)


class TestSendIn(BaseModel):
    to: str
    template: str
    language: Optional[str] = None
    params: List[str] = Field(default_factory=list)


def _json(value: Any) -> Any:
    """Make Mongo documents JSON safe (ObjectId and datetime)."""
    return jsonable_encoder(value, custom_encoder={ObjectId: str})


async def _guard(coro, invalid_status: int = 409):
    """Await ``coro`` and turn the errors operators can cause into HTTP errors."""
    try:
        return await coro
    except admin_actions.SendRefused as exc:
        status = {
            admin_actions.REASON_DISABLED: 409,
            admin_actions.REASON_NOT_ALLOWLISTED: 403,
        }.get(exc.reason, 422)
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    except TemplateValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except WhatsAppAPIError as exc:
        logger.error("Meta rejected an admin request: code=%s", exc.code)
        raise HTTPException(
            status_code=502,
            detail={
                "message": "Meta rejected the request",
                "meta_status": exc.status,
                "meta_code": exc.code,
                "meta_message": str(exc.error.get("message") or "")[:300],
            },
        ) from exc
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        logger.error("Admin request to Meta failed: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Request to Meta failed") from exc
    except ValueError as exc:
        if "not found" in str(exc).lower():
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        raise HTTPException(status_code=invalid_status, detail=str(exc)) from exc


# Templates -------------------------------------------------------------
@router.get("/templates")
async def list_templates():
    """Templates stored locally (refresh them with POST /admin/templates/sync)."""
    cursor = Database.collection(COL_TEMPLATES).find({}).sort(
        [("name", 1), ("language", 1)]
    ).limit(MAX_TEMPLATES_LISTED)
    return {"templates": _json([doc async for doc in cursor])}


@router.post("/templates/sync")
async def sync_templates():
    """Pull every template of the WABA from Meta."""
    return await _guard(templates.sync_templates())


@router.post("/templates", status_code=201)
async def create_template(spec: Dict[str, Any]):
    """Validate a template spec and submit it to Meta for approval."""
    return _json(await _guard(templates.create_template(spec), invalid_status=422))


# Contacts --------------------------------------------------------------
@router.post("/contacts/import")
async def import_contacts(file: UploadFile = File(...)):
    """
    Import contacts from a CSV upload. Rows without opt-in evidence or with an
    invalid phone number are rejected and listed with a reason.
    """
    raw = await file.read(MAX_CSV_BYTES + 1)
    if len(raw) > MAX_CSV_BYTES:
        raise HTTPException(status_code=413, detail="CSV file is larger than 5 MB")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail="CSV must be UTF-8") from exc
    if not text.strip():
        raise HTTPException(status_code=400, detail="CSV file is empty")
    # import_csv reads a single-line value as a file path. A newline makes sure
    # an uploaded body is always treated as CSV text.
    if not text.endswith("\n"):
        text += "\n"
    result = await contacts.import_csv(text, source_hint=file.filename or "upload")
    return {"accepted": result.accepted, "rejected": result.rejected}


# Campaigns -------------------------------------------------------------
@router.post("/campaigns", status_code=201)
async def create_campaign(body: CampaignIn):
    """Create a draft campaign. Nothing is sent until it is started."""
    campaign = await _guard(
        admin_actions.create_campaign_from_spec(body.model_dump(), "admin_api"),
        invalid_status=422,
    )
    return _json({"campaign_id": campaign["_id"], "status": campaign["status"]})


@router.post("/campaigns/{campaign_id}/dry-run")
async def dry_run_campaign(campaign_id: str):
    """Count who would be sent to and why others are skipped. Never calls Meta."""
    return _json(await _guard(campaigns.dry_run(campaign_id)))


@router.post("/campaigns/{campaign_id}/start")
async def start_campaign(campaign_id: str):
    """Queue the audience and start (or resume) the campaign."""
    return _json(await _guard(admin_actions.launch_campaign(campaign_id)))


@router.post("/campaigns/{campaign_id}/pause")
async def pause_campaign(campaign_id: str):
    await _guard(campaigns.pause_campaign(campaign_id))
    return {"status": campaigns.CAMPAIGN_PAUSED}


@router.post("/campaigns/{campaign_id}/cancel")
async def cancel_campaign(campaign_id: str):
    cancelled = await _guard(campaigns.cancel_campaign(campaign_id))
    return {"status": campaigns.CAMPAIGN_CANCELLED, "cancelled_recipients": cancelled}


@router.get("/campaigns/{campaign_id}/report")
async def campaign_report(campaign_id: str):
    campaign = await _guard(campaigns.get_campaign(campaign_id))
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    report = await reporting.campaign_report(campaign["_id"])
    return _json({**report, "status": campaign["status"]})


# Test send -------------------------------------------------------------
@router.post("/send-test")
async def send_test(body: TestSendIn):
    """Send one template to a number on TEST_SEND_ALLOWLIST (needs OUTBOUND_ENABLED)."""
    return await _guard(
        admin_actions.send_test_template(
            body.to,
            body.template,
            body.language or settings.DEFAULT_TEMPLATE_LANGUAGE,
            body.params,
        )
    )
