import asyncio

import pytest

from app.config import settings
from app.services.whatsapp import WhatsAppAPIError, WhatsAppService


@pytest.mark.asyncio
async def test_mark_as_read_api_request():
    service = WhatsAppService()
    service._send_request = lambda payload: _return_payload(payload)
    result = await service.mark_as_read("wamid-read")
    assert result["status"] == "read"
    assert result["message_id"] == "wamid-read"


@pytest.mark.asyncio
async def test_send_text_api_request():
    service = WhatsAppService()
    service._send_request = lambda payload: _return_payload(payload)
    result = await service.send_text_message("15551234567", "Hello")
    assert result["type"] == "text"
    assert result["text"]["body"] == "Hello"


async def _return_payload(payload):
    return payload


class FakeResponse:
    def __init__(self, status, data):
        self.status = status
        self.data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def json(self, content_type=None):
        return self.data


class FakeSession:
    def __init__(self, response):
        self.response = response

    def post(self, *args, **kwargs):
        return self.response


@pytest.mark.asyncio
async def test_meta_oauth_error_handling(monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_API_MAX_RETRIES", 0)
    service = WhatsAppService()
    service._session = FakeSession(FakeResponse(401, {"error": {
        "code": 190,
        "type": "OAuthException",
        "message": "Authentication Error",
        "fbtrace_id": "trace-id",
    }}))
    with pytest.raises(WhatsAppAPIError) as error:
        await service.send_text_message("15551234567", "Hello")
    assert error.value.status == 401
    assert error.value.error["code"] == 190


@pytest.mark.asyncio
async def test_meta_non_200_response(monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_API_MAX_RETRIES", 0)
    service = WhatsAppService()
    service._session = FakeSession(FakeResponse(400, {"error": {"code": 100, "message": "Bad request"}}))
    with pytest.raises(WhatsAppAPIError) as error:
        await service.send_text_message("15551234567", "Hello")
    assert error.value.status == 400


@pytest.mark.asyncio
async def test_timeout_handling():
    class TimeoutSession:
        def post(self, *args, **kwargs):
            return TimeoutContext()

    class TimeoutContext:
        async def __aenter__(self):
            raise asyncio.TimeoutError

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    service = WhatsAppService()
    service._session = TimeoutSession()
    with pytest.raises(asyncio.TimeoutError):
        await service.send_text_message("15551234567", "Hello")


# --- Meta client rework (FEAT-003) ---------------------------------------

from app.services import whatsapp as whatsapp_module  # noqa: E402


@pytest.fixture
def sleeps(monkeypatch):
    """Record backoff sleeps instead of waiting."""
    recorded = []

    async def fake_sleep(seconds):
        recorded.append(seconds)

    monkeypatch.setattr(whatsapp_module, "_sleep", fake_sleep)
    return recorded


@pytest.fixture
def alerts(monkeypatch):
    recorded = []

    async def fake_alert(severity, title, detail=""):
        recorded.append((severity, title, detail))

    monkeypatch.setattr(whatsapp_module, "send_alert", fake_alert)
    return recorded


@pytest.mark.asyncio
async def test_token_is_read_on_every_request(fake_meta, monkeypatch):
    # Set the first token explicitly: a shell may already export WHATSAPP_API_TOKEN.
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", "test-token")
    service = WhatsAppService()
    try:
        await service.send_text_message("15551230000", "one")
        monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", "rotated-token")
        await service.send_text_message("15551230000", "two")
    finally:
        await service.close()
    auth = [r.headers["Authorization"] for r in fake_meta.calls("messages")]
    assert auth == ["Bearer test-token", "Bearer rotated-token"]


@pytest.mark.asyncio
async def test_constructor_overrides(fake_meta):
    service = WhatsAppService(token="override", api_version="v99.0")
    try:
        await service.post_message({"messaging_product": "whatsapp", "to": "1"})
    finally:
        await service.close()
    recorded = fake_meta.calls("messages")[0]
    assert recorded.headers["Authorization"] == "Bearer override"
    assert recorded.path.startswith("/v99.0/")


@pytest.mark.asyncio
async def test_non_json_502_becomes_retryable_error(fake_meta, sleeps):
    fake_meta.queue_response("messages", 502, text="<html>Bad Gateway</html>")
    service = WhatsAppService()
    try:
        with pytest.raises(WhatsAppAPIError) as error:
            await service.send_text_message("15551230000", "Hello")
    finally:
        await service.close()
    assert error.value.status == 502
    assert error.value.error == {}
    assert error.value.code is None
    assert sleeps == []
    assert len(fake_meta.calls("messages")) == 1


@pytest.mark.asyncio
async def test_non_json_success_body_is_a_502(fake_meta):
    fake_meta.queue_response("messages", 200, text="not json")
    service = WhatsAppService()
    try:
        with pytest.raises(WhatsAppAPIError) as error:
            await service.send_text_message("15551230000", "Hello")
    finally:
        await service.close()
    assert error.value.status == 502


@pytest.mark.asyncio
async def test_throttle_then_success(fake_meta, sleeps):
    fake_meta.queue_response(
        "messages", 400, fake_meta.error_body(131056, "pair rate limit")
    )
    service = WhatsAppService()
    try:
        result = await service.send_text_message("15551230000", "Hello")
    finally:
        await service.close()
    assert result["messages"][0]["id"].startswith("wamid.")
    assert len(fake_meta.calls("messages")) == 2
    assert len(sleeps) == 1
    assert sleeps[0] >= 6


@pytest.mark.asyncio
async def test_retry_after_header_is_a_lower_bound(fake_meta, sleeps):
    fake_meta.queue_response(
        "messages", 429, fake_meta.error_body(130429), headers={"Retry-After": "45"}
    )
    service = WhatsAppService()
    try:
        await service.send_text_message("15551230000", "Hello")
    finally:
        await service.close()
    assert sleeps == [45.0]


@pytest.mark.asyncio
async def test_throttle_gives_up_after_max_retries(fake_meta, sleeps, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_API_MAX_RETRIES", 2)
    for _ in range(3):
        fake_meta.queue_response("messages", 429, fake_meta.error_body(130429))
    service = WhatsAppService()
    try:
        with pytest.raises(WhatsAppAPIError) as error:
            await service.send_text_message("15551230000", "Hello")
    finally:
        await service.close()
    assert error.value.code == 130429
    assert len(fake_meta.calls("messages")) == 3
    assert len(sleeps) == 2
    assert sleeps[1] > sleeps[0]


@pytest.mark.asyncio
async def test_no_retry_on_500(fake_meta, sleeps):
    fake_meta.queue_response("messages", 500, fake_meta.error_body(2, "oops"))
    service = WhatsAppService()
    try:
        with pytest.raises(WhatsAppAPIError) as error:
            await service.send_text_message("15551230000", "Hello")
    finally:
        await service.close()
    assert error.value.status == 500
    assert len(fake_meta.calls("messages")) == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_no_retry_on_non_throttle_error(fake_meta, sleeps):
    fake_meta.queue_response("messages", 400, fake_meta.error_body(131050))
    service = WhatsAppService()
    try:
        with pytest.raises(WhatsAppAPIError) as error:
            await service.send_text_message("15551230000", "Hello")
    finally:
        await service.close()
    assert error.value.code == 131050
    assert len(fake_meta.calls("messages")) == 1


@pytest.mark.asyncio
async def test_error_exposes_code_and_subcode():
    error = WhatsAppAPIError(401, {"code": 190, "error_subcode": 463})
    assert (error.code, error.subcode) == (190, 463)


@pytest.mark.asyncio
async def test_auth_error_raises_an_alert(fake_meta, alerts, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_API_MAX_RETRIES", 0)
    fake_meta.queue_response("messages", 401, fake_meta.error_body(190))
    service = WhatsAppService()
    try:
        with pytest.raises(WhatsAppAPIError):
            await service.send_text_message("15551230000", "Hello")
    finally:
        await service.close()
    assert len(alerts) == 1
    assert alerts[0][0] == "critical"
    assert "test-token" not in alerts[0][2]


@pytest.mark.asyncio
async def test_http_401_without_code_raises_an_alert(fake_meta, alerts):
    fake_meta.queue_response("messages", 401, {})
    service = WhatsAppService()
    try:
        with pytest.raises(WhatsAppAPIError):
            await service.send_text_message("15551230000", "Hello")
    finally:
        await service.close()
    assert len(alerts) == 1


@pytest.mark.asyncio
async def test_other_errors_do_not_alert(fake_meta, alerts):
    fake_meta.queue_response("messages", 400, fake_meta.error_body(131050))
    service = WhatsAppService()
    try:
        with pytest.raises(WhatsAppAPIError):
            await service.send_text_message("15551230000", "Hello")
    finally:
        await service.close()
    assert alerts == []


@pytest.mark.asyncio
async def test_send_template_payload(fake_meta):
    components = [{"type": "body", "parameters": [{"type": "text", "text": "Asha"}]}]
    service = WhatsAppService()
    try:
        await service.send_template(
            "15551230000",
            "welcome_offer",
            "en_US",
            components=components,
            biz_opaque_callback_data="camp1:rec1",
        )
    finally:
        await service.close()
    assert fake_meta.calls("messages")[0].json == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": "15551230000",
        "type": "template",
        "template": {
            "name": "welcome_offer",
            "language": {"code": "en_US"},
            "components": components,
        },
        "biz_opaque_callback_data": "camp1:rec1",
    }


@pytest.mark.asyncio
async def test_send_template_without_optional_fields(fake_meta):
    service = WhatsAppService()
    try:
        await service.send_template("15551230000", "hello_world", "en_US")
    finally:
        await service.close()
    body = fake_meta.calls("messages")[0].json
    assert "biz_opaque_callback_data" not in body
    assert "components" not in body["template"]


@pytest.mark.asyncio
async def test_post_message_sends_payload_unchanged(fake_meta):
    payload = {"messaging_product": "whatsapp", "to": "1", "type": "text",
               "text": {"body": "x"}}
    service = WhatsAppService()
    try:
        await service.post_message(payload)
    finally:
        await service.close()
    assert fake_meta.calls("messages")[0].json == payload


@pytest.mark.asyncio
async def test_graph_get_post_delete(fake_meta):
    waba = settings.WHATSAPP_BUSINESS_ACCOUNT_ID
    service = WhatsAppService()
    try:
        created = await service.graph_post(
            f"{waba}/message_templates",
            json={"name": "promo", "language": "en_US", "category": "MARKETING"},
        )
        listed = await service.graph_get(
            f"/{waba}/message_templates", params={"limit": "10"}
        )
        deleted = await service.graph_delete(
            f"{waba}/message_templates", params={"name": "promo"}
        )
    finally:
        await service.close()
    assert created["status"] == "PENDING"
    assert [t["name"] for t in listed["data"]] == ["promo"]
    assert deleted == {"success": True}
    assert fake_meta.calls("templates_get")[0].query == {"limit": "10"}
    assert fake_meta.calls("templates_delete")[0].query == {"name": "promo"}


@pytest.mark.asyncio
async def test_graph_post_raw_data_and_header_override(fake_meta):
    service = WhatsAppService()
    try:
        await service.graph_post(
            "upload:ABC",
            data=b"file-bytes",
            headers={"Authorization": "OAuth test-token", "file_offset": "0"},
        )
    finally:
        await service.close()
    recorded = fake_meta.calls("upload_session")[0]
    assert recorded.body == b"file-bytes"
    assert recorded.headers["Authorization"] == "OAuth test-token"
    assert recorded.headers["file_offset"] == "0"


@pytest.mark.asyncio
async def test_graph_get_raises_classified_error(fake_meta, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_API_MAX_RETRIES", 0)
    fake_meta.queue_response(
        "phone", 400, fake_meta.error_body(100, "Unsupported get request")
    )
    service = WhatsAppService()
    try:
        with pytest.raises(WhatsAppAPIError) as error:
            await service.graph_get(settings.WHATSAPP_PHONE_NUMBER_ID)
    finally:
        await service.close()
    assert error.value.code == 100


@pytest.mark.asyncio
async def test_subscribe_waba_posts_to_the_waba(fake_meta):
    service = WhatsAppService()
    try:
        result = await service.subscribe_waba()
    finally:
        await service.close()
    assert result == {"success": True}
    assert len(fake_meta.calls("subscribed_apps_post")) == 1
