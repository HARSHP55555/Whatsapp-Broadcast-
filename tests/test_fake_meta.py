import aiohttp
import pytest

from app.config import settings
from tests.fake_meta import REQUIRED_SCOPES, ROUTES

V = settings.WHATSAPP_API_VERSION


async def _call(fake_meta, method, path, **kwargs):
    url = f"{settings.WHATSAPP_API_BASE_URL}/{V}/{path}"
    async with aiohttp.ClientSession() as session:
        async with session.request(method, url, **kwargs) as response:
            body = await response.json(content_type=None)
            return response.status, body


@pytest.mark.asyncio
async def test_messages_route_returns_unique_wamids(fake_meta):
    phone = settings.WHATSAPP_PHONE_NUMBER_ID
    payload = {"messaging_product": "whatsapp", "to": "15551230000"}
    _, first = await _call(fake_meta, "POST", f"{phone}/messages", json=payload)
    _, second = await _call(fake_meta, "POST", f"{phone}/messages", json=payload)
    assert first["messages"][0]["id"] != second["messages"][0]["id"]
    assert first["contacts"][0]["wa_id"] == "15551230000"
    assert fake_meta.sent_messages == [payload, payload]


@pytest.mark.asyncio
async def test_phone_and_waba_are_told_apart_by_id(fake_meta):
    _, phone = await _call(fake_meta, "GET", settings.WHATSAPP_PHONE_NUMBER_ID)
    _, waba = await _call(fake_meta, "GET", settings.WHATSAPP_BUSINESS_ACCOUNT_ID)
    assert phone["quality_rating"] == "GREEN"
    assert "whatsapp_business_manager_messaging_limit" in phone
    assert waba["account_review_status"] == "APPROVED"
    assert [r.route for r in fake_meta.requests] == ["phone", "waba"]


@pytest.mark.asyncio
async def test_other_ids_use_the_object_route(fake_meta):
    status, body = await _call(fake_meta, "GET", "tmpl-77?fields=status")
    assert status == 200
    assert body["id"] == "tmpl-77"
    assert fake_meta.calls("object")[0].query == {"fields": "status"}


@pytest.mark.asyncio
async def test_waba_sub_routes(fake_meta):
    waba = settings.WHATSAPP_BUSINESS_ACCOUNT_ID
    _, numbers = await _call(fake_meta, "GET", f"{waba}/phone_numbers")
    _, subs = await _call(fake_meta, "GET", f"{waba}/subscribed_apps")
    _, subscribed = await _call(fake_meta, "POST", f"{waba}/subscribed_apps")
    assert numbers["data"][0]["id"] == settings.WHATSAPP_PHONE_NUMBER_ID
    assert subs["data"][0]["whatsapp_business_api_data"]["id"] == fake_meta.app_id
    assert subscribed == {"success": True}


@pytest.mark.asyncio
async def test_template_create_list_delete(fake_meta):
    waba = settings.WHATSAPP_BUSINESS_ACCOUNT_ID
    spec = {"name": "promo", "language": "en_US", "category": "MARKETING",
            "components": [{"type": "BODY", "text": "Hi"}]}
    _, created = await _call(fake_meta, "POST", f"{waba}/message_templates", json=spec)
    assert created["status"] == "PENDING"
    _, listed = await _call(fake_meta, "GET", f"{waba}/message_templates")
    assert [t["name"] for t in listed["data"]] == ["promo"]
    _, filtered = await _call(fake_meta, "GET", f"{waba}/message_templates?name=other")
    assert filtered["data"] == []
    _, deleted = await _call(fake_meta, "DELETE", f"{waba}/message_templates?name=promo")
    assert deleted == {"success": True}
    assert fake_meta.templates == []


@pytest.mark.asyncio
async def test_debug_token_and_uploads(fake_meta):
    _, token = await _call(fake_meta, "GET", "debug_token?input_token=x")
    assert token["data"]["is_valid"] is True
    assert token["data"]["scopes"] == REQUIRED_SCOPES
    _, session = await _call(fake_meta, "POST", f"{fake_meta.app_id}/uploads")
    assert session["id"].startswith("upload:")
    _, uploaded = await _call(fake_meta, "POST", session["id"], data=b"bytes")
    assert uploaded["h"]
    assert fake_meta.calls("upload_session")[0].body == b"bytes"


@pytest.mark.asyncio
async def test_queued_responses_are_one_shot_and_fifo(fake_meta):
    phone = settings.WHATSAPP_PHONE_NUMBER_ID
    fake_meta.queue_response("messages", 500, {"error": {"code": 1}})
    fake_meta.queue_response("messages", 400, text="plain", headers={"X-Test": "1"})
    first_status, _ = await _call(fake_meta, "POST", f"{phone}/messages", json={})
    url = f"{settings.WHATSAPP_API_BASE_URL}/{V}/{phone}/messages"
    async with aiohttp.ClientSession() as session:
        async with session.post(url, json={}) as response:
            assert response.status == 400
            assert await response.text() == "plain"
            assert response.headers["X-Test"] == "1"
    third_status, _ = await _call(fake_meta, "POST", f"{phone}/messages", json={})
    assert (first_status, third_status) == (500, 200)


@pytest.mark.asyncio
async def test_set_handler_overrides_default(fake_meta):
    async def handler(request):
        return 200, {"id": "custom", "quality_rating": "RED"}

    fake_meta.set_handler("phone", handler)
    _, body = await _call(fake_meta, "GET", settings.WHATSAPP_PHONE_NUMBER_ID)
    assert body["quality_rating"] == "RED"


@pytest.mark.asyncio
async def test_requests_are_recorded(fake_meta):
    phone = settings.WHATSAPP_PHONE_NUMBER_ID
    await _call(fake_meta, "POST", f"{phone}/messages", json={"a": 1},
                headers={"Authorization": "Bearer abc"})
    recorded = fake_meta.calls("messages")[0]
    assert recorded.method == "POST"
    assert recorded.json == {"a": 1}
    assert recorded.headers["Authorization"] == "Bearer abc"
    assert recorded.path == f"/{V}/{phone}/messages"


@pytest.mark.asyncio
async def test_expected_token_rejects_other_tokens(fake_meta):
    fake_meta.expected_token = "good"
    path = settings.WHATSAPP_PHONE_NUMBER_ID
    status, body = await _call(fake_meta, "GET", path,
                               headers={"Authorization": "Bearer bad"})
    assert status == 401
    assert body["error"]["code"] == 190
    status, _ = await _call(fake_meta, "GET", path,
                            headers={"Authorization": "Bearer good"})
    assert status == 200


def test_unknown_route_name_is_rejected():
    from tests.fake_meta import FakeMeta

    fake = FakeMeta()
    with pytest.raises(ValueError):
        fake.queue_response("nope", 200, {})
    with pytest.raises(ValueError):
        fake.set_handler("nope", None)


def test_every_documented_route_has_a_default():
    from tests.fake_meta import FakeMeta

    for name in ROUTES:
        assert hasattr(FakeMeta, f"_default_{name}"), name
