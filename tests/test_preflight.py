"""Preflight checks against the fake Meta server."""
import json
import time

import pytest

from app.config import settings
from app.services import preflight, whatsapp
from app.services.preflight import FAIL, PASS, SKIP, WARN, run_preflight

SECRET_TOKEN = "super-secret-token-value"
SECRET_APP_SECRET = "super-secret-app-secret"


@pytest.fixture
def account(fake_meta, monkeypatch):
    """A fully configured, healthy account (the all-green baseline)."""
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", SECRET_TOKEN)
    monkeypatch.setattr(settings, "WHATSAPP_APP_ID", fake_meta.app_id)
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", SECRET_APP_SECRET)
    monkeypatch.setattr(settings, "ALLOW_UNSIGNED_WEBHOOKS", False)

    async def subscribed(request):
        return 200, {
            "data": [
                {
                    "whatsapp_business_api_data": {"id": fake_meta.app_id, "name": "App"},
                    "subscribed_fields": list(preflight.REQUIRED_WEBHOOK_FIELDS),
                }
            ]
        }

    fake_meta.set_handler("subscribed_apps_get", subscribed)
    fake_meta.templates.append(
        {
            "id": "t1",
            "name": "order_update",
            "language": "en_US",
            "status": "APPROVED",
            "category": "UTILITY",
            "quality_score": {"score": "GREEN"},
            "components": [],
        }
    )
    return fake_meta


def statuses(report):
    return {c.name: c.status for c in report.checks}


def failed(report):
    return sorted(n for n, s in statuses(report).items() if s == FAIL)


@pytest.mark.asyncio
async def test_all_green(account):
    report = await run_preflight()

    assert report.exit_code == 0
    assert failed(report) == []
    assert [c.name for c in report.checks if c.status == WARN] == ["payment method"]
    assert report.get("payment method").detail == (
        "not exposed by the API, check WhatsApp Manager"
    )
    assert statuses(report)["token scopes"] == PASS
    assert statuses(report)["phone number in WABA"] == PASS
    assert statuses(report)["webhook subscription"] == PASS
    assert statuses(report)["webhook fields"] == PASS
    assert report.get("messaging limit").detail == "TIER_250"
    template = report.get("template order_update (en_US)")
    assert template.status == PASS
    assert "status=APPROVED category=UTILITY language=en_US quality=GREEN" in template.detail


@pytest.mark.asyncio
async def test_report_never_contains_secret_values(account):
    report = await run_preflight()
    text = report.format() + json.dumps(report.to_dict())
    assert SECRET_TOKEN not in text
    assert SECRET_APP_SECRET not in text
    assert "env WHATSAPP_API_TOKEN: set" in report.format()


@pytest.mark.asyncio
async def test_expired_token_reported_by_debug_token(account):
    async def expired(request):
        return 200, {
            "data": {
                "app_id": account.app_id,
                "is_valid": False,
                "expires_at": int(time.time()) - 3600,
                "scopes": list(preflight.REQUIRED_SCOPES),
            }
        }

    account.set_handler("debug_token", expired)
    report = await run_preflight()

    assert report.exit_code == 1
    assert failed(report) == ["token expiry", "token valid"]


@pytest.mark.asyncio
async def test_rejected_token_fails_every_call_without_crashing(account):
    account.expected_token = "a-different-token"

    report = await run_preflight()

    assert report.exit_code == 1
    assert "code=190" in report.get("token valid").detail
    assert statuses(report)["token scopes"] == SKIP
    assert statuses(report)["account review"] == FAIL
    assert statuses(report)["phone number in WABA"] == FAIL
    assert statuses(report)["webhook subscription"] == FAIL
    assert statuses(report)["templates"] == FAIL


@pytest.mark.asyncio
async def test_token_expiring_soon_is_a_warning(account):
    async def soon(request):
        return 200, {
            "data": {
                "app_id": account.app_id,
                "is_valid": True,
                "expires_at": int(time.time()) + 3600,
                "scopes": list(preflight.REQUIRED_SCOPES),
            }
        }

    account.set_handler("debug_token", soon)
    report = await run_preflight()
    assert statuses(report)["token expiry"] == WARN
    assert report.exit_code == 0


@pytest.mark.asyncio
async def test_token_for_another_app_fails(account, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_APP_ID", "999")
    report = await run_preflight()
    assert report.get("token app").status == FAIL


@pytest.mark.asyncio
async def test_wrong_phone_and_waba_pair(account):
    async def other_numbers(request):
        return 200, {"data": [{"id": "777000777"}]}

    account.set_handler("phone_numbers", other_numbers)
    account.queue_response("phone", 400, account.error_body(100, "Unsupported get request"))

    report = await run_preflight()

    assert report.exit_code == 1
    assert report.get("phone number in WABA").status == FAIL
    assert "not a phone number of this WABA" in report.get("phone number in WABA").detail
    assert report.get("phone status").status == FAIL
    assert "code=100" in report.get("phone status").detail
    assert statuses(report)["phone quality"] == SKIP


@pytest.mark.asyncio
async def test_no_subscription(account):
    async def none(request):
        return 200, {"data": []}

    account.set_handler("subscribed_apps_get", none)
    report = await run_preflight()

    assert report.exit_code == 1
    assert failed(report) == ["webhook subscription"]
    assert statuses(report)["webhook fields"] == SKIP


@pytest.mark.asyncio
async def test_subscription_to_another_app_is_not_this_app(account):
    async def other(request):
        return 200, {
            "data": [{"whatsapp_business_api_data": {"id": "1"}, "subscribed_fields": ["messages"]}]
        }

    account.set_handler("subscribed_apps_get", other)
    report = await run_preflight()
    assert report.get("webhook subscription").status == FAIL


@pytest.mark.asyncio
async def test_missing_webhook_fields(account):
    async def partial(request):
        return 200, {
            "data": [
                {
                    "whatsapp_business_api_data": {"id": account.app_id},
                    "subscribed_fields": ["messages", "account_alerts"],
                }
            ]
        }

    account.set_handler("subscribed_apps_get", partial)
    report = await run_preflight()
    check = report.get("webhook fields")
    assert check.status == WARN
    assert "message_template_status_update" in check.detail
    assert "account_alerts" not in check.detail
    assert report.exit_code == 0

    async def no_messages(request):
        return 200, {
            "data": [
                {
                    "whatsapp_business_api_data": {"id": account.app_id},
                    "subscribed_fields": ["account_alerts"],
                }
            ]
        }

    account.set_handler("subscribed_apps_get", no_messages)
    assert (await run_preflight()).get("webhook fields").status == FAIL


@pytest.mark.asyncio
async def test_default_fake_subscription_without_all_fields_warns(account):
    # The fake's default subscription only lists "messages".
    account._handlers.pop("subscribed_apps_get")
    report = await run_preflight()
    assert report.get("webhook fields").status == WARN
    assert report.exit_code == 0


@pytest.mark.asyncio
async def test_missing_scopes(account):
    async def one_scope(request):
        return 200, {
            "data": {
                "app_id": account.app_id,
                "is_valid": True,
                "expires_at": 0,
                "scopes": ["whatsapp_business_messaging"],
            }
        }

    account.set_handler("debug_token", one_scope)
    report = await run_preflight()

    assert report.exit_code == 1
    assert failed(report) == ["token scopes"]
    assert report.get("token scopes").detail == "missing whatsapp_business_management"


@pytest.mark.asyncio
async def test_throttled_call_becomes_fail_with_code(account, monkeypatch):
    async def no_sleep(seconds):
        return None

    monkeypatch.setattr(whatsapp, "_sleep", no_sleep)
    for _ in range(settings.WHATSAPP_API_MAX_RETRIES + 1):
        account.queue_response(
            "templates_get", 429, account.error_body(130429, "Rate limit hit")
        )

    report = await run_preflight()

    assert report.exit_code == 1
    assert failed(report) == ["templates"]
    assert "code=130429" in report.get("templates").detail
    assert len(account.calls("templates_get")) == settings.WHATSAPP_API_MAX_RETRIES + 1


@pytest.mark.asyncio
async def test_non_json_response_is_a_fail_not_a_crash(account):
    account.queue_response("waba", 200, text="<html>bad gateway</html>")
    report = await run_preflight()
    assert report.get("account review").status == FAIL
    assert report.get("business verification").status == SKIP
    assert report.exit_code == 1


@pytest.mark.asyncio
async def test_timeout_is_a_fail(account, monkeypatch):
    import asyncio

    async def boom(self, path, params=None):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(whatsapp.WhatsAppService, "graph_get", boom)
    report = await run_preflight()
    assert report.get("token valid").detail == "request to Meta timed out"
    assert report.exit_code == 1


@pytest.mark.asyncio
async def test_missing_env_skips_graph_checks(fake_meta, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", "")
    monkeypatch.setattr(settings, "WHATSAPP_APP_ID", "")
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", None)
    monkeypatch.setattr(settings, "WEBHOOK_VERIFY_TOKEN", "")
    monkeypatch.setattr(settings, "ALLOW_UNSIGNED_WEBHOOKS", False)

    report = await run_preflight()

    assert report.exit_code == 1
    assert fake_meta.requests == []
    result = statuses(report)
    for name in (
        "env WHATSAPP_API_TOKEN",
        "env WHATSAPP_APP_ID",
        "env WHATSAPP_APP_SECRET",
        "env WEBHOOK_VERIFY_TOKEN",
    ):
        assert result[name] == FAIL
    assert result["env WHATSAPP_BUSINESS_ACCOUNT_ID"] == PASS
    assert result["env WHATSAPP_PHONE_NUMBER_ID"] == PASS
    for name in ("token valid", "account review", "templates", "webhook subscription"):
        assert result[name] == SKIP
    assert "needs WHATSAPP_API_TOKEN" in report.get("token valid").detail


@pytest.mark.asyncio
async def test_missing_app_secret_is_warn_when_unsigned_allowed(account, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", None)
    monkeypatch.setattr(settings, "ALLOW_UNSIGNED_WEBHOOKS", True)
    report = await run_preflight()
    assert report.get("env WHATSAPP_APP_SECRET").status == WARN
    assert report.exit_code == 0


@pytest.mark.asyncio
async def test_unhealthy_phone_and_waba(account):
    async def phone(request):
        return 200, {
            "id": account.phone_number_id,
            "quality_rating": "RED",
            "status": "RESTRICTED",
        }

    async def waba(request):
        return 200, {
            "id": account.waba_id,
            "account_review_status": "PENDING",
            "business_verification_status": "not_verified",
        }

    account.set_handler("phone", phone)
    account.set_handler("waba", waba)
    report = await run_preflight()

    assert failed(report) == ["phone quality", "phone status"]
    assert report.get("account review").status == WARN
    assert report.get("business verification").status == WARN
    assert report.get("messaging limit").status == WARN


@pytest.mark.asyncio
async def test_template_problems_are_warnings(account):
    account.templates.append(
        {"id": "t2", "name": "paused_one", "language": "hi", "status": "PAUSED",
         "category": "MARKETING", "quality_score": {"score": "RED"}, "components": []}
    )
    report = await run_preflight()
    check = report.get("template paused_one (hi)")
    assert check.status == WARN
    assert "quality=RED" in check.detail
    assert report.get("templates").detail == "1 of 2 APPROVED"
    assert report.exit_code == 0


@pytest.mark.asyncio
async def test_no_approved_templates_warns(account):
    account.templates.clear()
    report = await run_preflight()
    assert report.get("templates").status == WARN
    assert report.exit_code == 0


@pytest.mark.asyncio
async def test_preflight_uses_given_service_and_leaves_it_open(account):
    service = whatsapp.WhatsAppService()
    try:
        report = await run_preflight(service)
        assert report.exit_code == 0
        assert service._session is not None and not service._session.closed
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_preflight_does_not_write(account):
    await run_preflight()
    assert [r.method for r in account.requests if r.method != "GET"] == []
