"""FastAPI webhook endpoints for Meta WhatsApp Cloud API."""

import hashlib
import hmac
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from app.config import settings
from app.services import events
from app.services.message_handler import MessageHandler
from app.utils.logger import logger

router = APIRouter()
message_handler = MessageHandler()


@router.get("")
async def verify_webhook(
    hub_mode: Optional[str] = Query(default=None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(default=None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(default=None, alias="hub.challenge"),
):
    if not hub_mode or not hub_verify_token or not hub_challenge:
        raise HTTPException(status_code=400, detail="Missing webhook verification parameter")
    if hub_mode != "subscribe":
        raise HTTPException(status_code=400, detail="Invalid hub.mode")
    if not hmac.compare_digest(hub_verify_token, settings.WEBHOOK_VERIFY_TOKEN):
        raise HTTPException(status_code=403, detail="Invalid verify token")
    return PlainTextResponse(content=hub_challenge, status_code=200)


@router.post("")
async def receive_message(request: Request, background_tasks: BackgroundTasks):
    raw_body = await request.body()
    if not _signature_accepted(raw_body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status_code=403, detail="Invalid webhook signature")
    try:
        body = await request.json()
    except ValueError:
        logger.warning("Ignoring webhook with invalid JSON")
        return JSONResponse(content={"status": "ok"}, status_code=200)
    if not isinstance(body, dict) or body.get("object") not in (None, "whatsapp_business_account"):
        logger.info("Ignoring unsupported webhook object")
        return JSONResponse(content={"status": "ok"}, status_code=200)
    try:
        event_id, needs_processing = await events.persist_event(raw_body, body)
    except Exception as error:
        # Not stored: answer 5xx so Meta redelivers the event.
        logger.error("Could not persist webhook event: %s", type(error).__name__)
        return JSONResponse(content={"status": "unavailable"}, status_code=503)
    if needs_processing:
        background_tasks.add_task(events.process_event, event_id)
    return JSONResponse(content={"status": "ok"}, status_code=200)


def _signature_accepted(raw_body: bytes, signature: Optional[str]) -> bool:
    """
    Decide whether a POST may be processed. With an app secret configured the
    signature is always verified. Without one, requests are accepted only when
    ALLOW_UNSIGNED_WEBHOOKS is set (local development and tests).
    """
    if settings.WHATSAPP_APP_SECRET:
        if verify_signature(raw_body, signature):
            return True
        logger.warning("Rejected webhook with invalid X-Hub-Signature-256")
        return False
    if settings.ALLOW_UNSIGNED_WEBHOOKS:
        return True
    logger.error("Rejected webhook: WHATSAPP_APP_SECRET is not set and unsigned webhooks are not allowed")
    return False


def verify_signature(payload: bytes, signature: Optional[str]) -> bool:
    """Verify X-Hub-Signature-256 using the Meta App Secret."""
    if not settings.WHATSAPP_APP_SECRET or not signature:
        return False
    prefix, separator, provided_digest = signature.partition("=")
    if prefix != "sha256" or not separator or len(provided_digest) != 64:
        return False
    expected_digest = hmac.new(
        settings.WHATSAPP_APP_SECRET.encode(), payload, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected_digest, provided_digest)
