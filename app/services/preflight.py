"""
Preflight: read-only checks of the Meta account before outbound sending.

``run_preflight()`` returns a ``PreflightReport`` of ``Check`` results. A failed
Graph call becomes a FAIL check with the Meta error code; it never raises. The
report never contains environment values, only variable names.

Graph fields used (confirmed against Meta's docs, see the FEAT-005 findings):
``debug_token`` (data.is_valid, expires_at, scopes, app_id), WABA
(``account_review_status``, ``business_verification_status``), phone number
(``quality_rating``, ``status``, ``whatsapp_business_manager_messaging_limit``),
``{waba}/phone_numbers``, ``{waba}/subscribed_apps`` and ``{waba}/message_templates``.
"""
import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from app.config import settings
from app.services.templates import fetch_remote_templates, graph_paginate
from app.services.whatsapp import WhatsAppAPIError, WhatsAppService
from app.utils.logger import logger

PASS = "PASS"
FAIL = "FAIL"
WARN = "WARN"
SKIP = "SKIP"

REQUIRED_SCOPES = ("whatsapp_business_messaging", "whatsapp_business_management")
# Webhook fields this app handles (see the dispatch table in events.py).
REQUIRED_WEBHOOK_FIELDS = (
    "messages",
    "message_template_status_update",
    "message_template_quality_update",
    "phone_number_quality_update",
    "account_update",
    "account_alerts",
    "business_capability_update",
    "user_preferences",
)
PHONE_FIELDS = (
    "id,display_phone_number,verified_name,quality_rating,status,"
    "code_verification_status,whatsapp_business_manager_messaging_limit"
)
WABA_FIELDS = "id,name,account_review_status,business_verification_status"

_TOKEN_EXPIRY_WARN_SECONDS = 7 * 24 * 3600
_MAX_TEMPLATE_CHECKS = 50
_MAX_DETAIL = 300
PAYMENT_DETAIL = "not exposed by the API, check WhatsApp Manager"


@dataclass
class Check:
    """One preflight result."""

    name: str
    status: str
    detail: str = ""


@dataclass
class PreflightReport:
    """All checks of one run."""

    checks: List[Check] = field(default_factory=list)

    def add(self, name: str, status: str, detail: str = "") -> Check:
        check = Check(name, status, detail)
        self.checks.append(check)
        return check

    def get(self, name: str) -> Optional[Check]:
        return next((c for c in self.checks if c.name == name), None)

    @property
    def exit_code(self) -> int:
        """1 when any check FAILed, otherwise 0."""
        return 1 if any(c.status == FAIL for c in self.checks) else 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "exit_code": self.exit_code,
            "checks": [
                {"name": c.name, "status": c.status, "detail": c.detail}
                for c in self.checks
            ],
        }

    def format(self) -> str:
        """Plain text, one line per check."""
        lines = [f"{c.status:<4}  {c.name}: {c.detail}".rstrip() for c in self.checks]
        lines.append(f"exit code {self.exit_code}")
        return "\n".join(lines)


def _error_detail(exc: BaseException) -> str:
    """Safe description of a failed call: Meta code and message, no payloads."""
    if isinstance(exc, WhatsAppAPIError):
        message = str(exc.error.get("message") or "")[:_MAX_DETAIL]
        return f"Meta error code={exc.code} subcode={exc.subcode} http={exc.status}: {message}"
    if isinstance(exc, asyncio.TimeoutError):
        return "request to Meta timed out"
    return f"request failed ({type(exc).__name__})"


async def _call(coro) -> Tuple[Optional[Any], Optional[str]]:
    """Await a Graph call. Returns (result, None) or (None, error detail)."""
    try:
        return await coro, None
    except (WhatsAppAPIError, asyncio.TimeoutError, aiohttp.ClientError) as exc:
        return None, _error_detail(exc)
    except Exception as exc:  # preflight must never crash
        logger.error("Preflight call failed: %s", type(exc).__name__)
        return None, _error_detail(exc)


def _check_env(report: PreflightReport) -> List[str]:
    """Env checks (names only). Returns the missing names that block Graph checks."""
    required = (
        ("WHATSAPP_API_TOKEN", settings.WHATSAPP_API_TOKEN),
        ("WHATSAPP_BUSINESS_ACCOUNT_ID", settings.WHATSAPP_BUSINESS_ACCOUNT_ID),
        ("WHATSAPP_PHONE_NUMBER_ID", settings.WHATSAPP_PHONE_NUMBER_ID),
        ("WHATSAPP_APP_ID", settings.WHATSAPP_APP_ID),
        ("WEBHOOK_VERIFY_TOKEN", settings.WEBHOOK_VERIFY_TOKEN),
    )
    blockers = []
    for name, value in required:
        if (value or "").strip():
            report.add(f"env {name}", PASS, "set")
        else:
            report.add(f"env {name}", FAIL, "not set")
            if name in (
                "WHATSAPP_API_TOKEN",
                "WHATSAPP_BUSINESS_ACCOUNT_ID",
                "WHATSAPP_PHONE_NUMBER_ID",
            ):
                blockers.append(name)
    if (settings.WHATSAPP_APP_SECRET or "").strip():
        report.add("env WHATSAPP_APP_SECRET", PASS, "set")
    elif settings.ALLOW_UNSIGNED_WEBHOOKS:
        report.add(
            "env WHATSAPP_APP_SECRET",
            WARN,
            "not set; webhooks are accepted unsigned (ALLOW_UNSIGNED_WEBHOOKS)",
        )
    else:
        report.add("env WHATSAPP_APP_SECRET", FAIL, "not set")
    return blockers


async def _check_token(report: PreflightReport, client: WhatsAppService) -> None:
    app_id = settings.WHATSAPP_APP_ID
    secret = settings.WHATSAPP_APP_SECRET
    access = f"{app_id}|{secret}" if app_id and secret else client.token
    result, error = await _call(
        client.graph_get("debug_token", {"input_token": client.token, "access_token": access})
    )
    if error:
        report.add("token valid", FAIL, error)
        for name in ("token expiry", "token scopes"):
            report.add(name, SKIP, "debug_token call failed")
        return
    data = (result or {}).get("data") or {}
    if data.get("is_valid") is True:
        report.add("token valid", PASS, f"type={data.get('type', 'unknown')}")
    else:
        report.add("token valid", FAIL, "debug_token reports the token as invalid")
    if app_id and data.get("app_id") and str(data["app_id"]) != str(app_id):
        report.add("token app", FAIL, "token belongs to a different app than WHATSAPP_APP_ID")
    _check_expiry(report, data)
    granted = set(data.get("scopes") or [])
    missing = [s for s in REQUIRED_SCOPES if s not in granted]
    if missing:
        report.add("token scopes", FAIL, "missing " + ", ".join(missing))
    else:
        report.add("token scopes", PASS, ", ".join(REQUIRED_SCOPES))


def _check_expiry(report: PreflightReport, data: Dict[str, Any]) -> None:
    expires_at = data.get("expires_at")
    if not expires_at:
        report.add("token expiry", PASS, "does not expire")
        return
    remaining = int(expires_at) - int(time.time())
    if remaining <= 0:
        report.add("token expiry", FAIL, "token has expired")
    elif remaining < _TOKEN_EXPIRY_WARN_SECONDS:
        report.add("token expiry", WARN, f"expires in {remaining // 3600} hours")
    else:
        report.add("token expiry", PASS, f"expires in {remaining // 86400} days")


async def _check_waba(report: PreflightReport, client: WhatsAppService) -> None:
    result, error = await _call(
        client.graph_get(
            settings.WHATSAPP_BUSINESS_ACCOUNT_ID, {"fields": WABA_FIELDS}
        )
    )
    if error:
        report.add("account review", FAIL, error)
        report.add("business verification", SKIP, "WABA lookup failed")
        return
    review = (result or {}).get("account_review_status")
    if review is None:
        report.add("account review", WARN, "account_review_status not returned")
    elif review == "APPROVED":
        report.add("account review", PASS, review)
    elif review == "REJECTED":
        report.add("account review", FAIL, review)
    else:
        report.add("account review", WARN, review)
    verification = (result or {}).get("business_verification_status")
    if verification is None:
        report.add(
            "business verification", WARN, "not exposed for this account, check WhatsApp Manager"
        )
    elif verification == "verified" or str(verification).upper() == "VERIFIED":
        report.add("business verification", PASS, str(verification))
    else:
        report.add(
            "business verification",
            WARN,
            f"{verification} (unverified businesses keep the low messaging limit)",
        )


async def _check_phone(report: PreflightReport, client: WhatsAppService) -> None:
    waba = settings.WHATSAPP_BUSINESS_ACCOUNT_ID
    phone_id = settings.WHATSAPP_PHONE_NUMBER_ID
    numbers, error = await _call(
        graph_paginate(client, f"{waba}/phone_numbers", {"fields": "id", "limit": 100})
    )
    if error:
        report.add("phone number in WABA", FAIL, error)
    elif any(str(n.get("id")) == str(phone_id) for n in numbers or []):
        report.add("phone number in WABA", PASS, "phone number id belongs to the WABA")
    else:
        report.add(
            "phone number in WABA",
            FAIL,
            "WHATSAPP_PHONE_NUMBER_ID is not a phone number of this WABA",
        )

    phone, error = await _call(client.graph_get(phone_id, {"fields": PHONE_FIELDS}))
    if error:
        for name in ("phone status", "phone quality", "messaging limit"):
            report.add(name, FAIL if name == "phone status" else SKIP, error)
        return
    phone = phone or {}
    status = phone.get("status")
    if status is None:
        report.add("phone status", WARN, "status not returned")
    elif status == "CONNECTED":
        report.add("phone status", PASS, status)
    elif status == "FLAGGED":
        report.add("phone status", WARN, status)
    else:
        report.add("phone status", FAIL, status)
    quality = phone.get("quality_rating")
    if quality == "GREEN":
        report.add("phone quality", PASS, quality)
    elif quality == "RED":
        report.add("phone quality", FAIL, quality)
    else:
        report.add("phone quality", WARN, quality or "not returned")
    limit = phone.get("whatsapp_business_manager_messaging_limit")
    if limit:
        report.add("messaging limit", PASS, str(limit))
    else:
        report.add("messaging limit", WARN, "whatsapp_business_manager_messaging_limit not returned")


async def _check_subscription(report: PreflightReport, client: WhatsAppService) -> None:
    app_id = settings.WHATSAPP_APP_ID
    if not app_id:
        for name in ("webhook subscription", "webhook fields"):
            report.add(name, SKIP, "WHATSAPP_APP_ID is not set")
        return
    apps, error = await _call(
        graph_paginate(client, f"{settings.WHATSAPP_BUSINESS_ACCOUNT_ID}/subscribed_apps")
    )
    if error:
        report.add("webhook subscription", FAIL, error)
        report.add("webhook fields", SKIP, "subscribed_apps call failed")
        return
    mine = None
    for item in apps or []:
        if str((item.get("whatsapp_business_api_data") or {}).get("id")) == str(app_id):
            mine = item
            break
    if mine is None:
        report.add("webhook subscription", FAIL, "this app is not subscribed to the WABA")
        report.add("webhook fields", SKIP, "no subscription")
        return
    report.add("webhook subscription", PASS, "app is subscribed to the WABA")
    fields = mine.get("subscribed_fields")
    if fields is None:
        report.add(
            "webhook fields",
            WARN,
            "subscribed fields not listed for this subscription; check the app webhook settings",
        )
        return
    missing = [f for f in REQUIRED_WEBHOOK_FIELDS if f not in fields]
    if not missing:
        report.add("webhook fields", PASS, ", ".join(REQUIRED_WEBHOOK_FIELDS))
    elif "messages" in missing:
        report.add("webhook fields", FAIL, "missing " + ", ".join(missing))
    else:
        report.add("webhook fields", WARN, "missing " + ", ".join(missing))


async def _check_templates(report: PreflightReport, client: WhatsAppService) -> None:
    templates, error = await _call(fetch_remote_templates(client))
    if error:
        report.add("templates", FAIL, error)
        return
    templates = templates or []
    approved = [t for t in templates if t.get("status") == "APPROVED"]
    if not templates:
        report.add("templates", WARN, "no templates found")
    elif not approved:
        report.add("templates", WARN, f"{len(templates)} template(s), none APPROVED")
    else:
        report.add("templates", PASS, f"{len(approved)} of {len(templates)} APPROVED")
    for item in templates[:_MAX_TEMPLATE_CHECKS]:
        status = item.get("status") or "UNKNOWN"
        quality = (item.get("quality_score") or {}).get("score") or "UNKNOWN"
        detail = (
            f"status={status} category={item.get('category')} "
            f"language={item.get('language')} quality={quality}"
        )
        healthy = status == "APPROVED" and quality in ("GREEN", "UNKNOWN")
        report.add(
            f"template {item.get('name')} ({item.get('language')})",
            PASS if healthy else WARN,
            detail,
        )
    if len(templates) > _MAX_TEMPLATE_CHECKS:
        report.add(
            "templates (more)",
            SKIP,
            f"{len(templates) - _MAX_TEMPLATE_CHECKS} more not listed",
        )


async def run_preflight(service: Optional[WhatsAppService] = None) -> PreflightReport:
    """
    Run every preflight check against Meta (read-only) and return the report.

    Missing token, WABA id or phone id skips the Graph checks.
    """
    report = PreflightReport()
    blockers = _check_env(report)
    if blockers:
        for name in (
            "token valid",
            "account review",
            "phone number in WABA",
            "webhook subscription",
            "templates",
        ):
            report.add(name, SKIP, "needs " + ", ".join(blockers))
    else:
        own = service is None
        client = service or WhatsAppService()
        try:
            await _check_token(report, client)
            await _check_waba(report, client)
            await _check_phone(report, client)
            await _check_subscription(report, client)
            await _check_templates(report, client)
        finally:
            if own:
                await client.close()
    report.add("payment method", WARN, PAYMENT_DETAIL)
    return report
