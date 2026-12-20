"""Admin REST API: authentication, the happy paths and the refusals."""
import httpx
import pytest
import pytest_asyncio

from app.config import settings
from app.main import app
from app.models.schemas import COL_CONTACTS, COL_MESSAGES

KEY = "test-admin-key"
HEADERS = {"X-API-Key": KEY}

CSV_HEADER = (
    "phone,name,opt_in_source,opt_in_consent_text,opt_in_timestamp,categories\n"
)
GOOD_ROW = (
    "+919876543210,Asha,website_form,I agree to order updates,"
    "2025-01-15T10:00:00+00:00,utility\n"
)
NO_EVIDENCE_ROW = "+919876543211,Ravi,,,,\n"


@pytest_asyncio.fixture
async def client(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", KEY)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def csv_upload(text):
    return {"file": ("contacts.csv", text.encode("utf-8"), "text/csv")}


async def make_template(fake_meta):
    fake_meta.templates.append(
        {
            "id": "t1",
            "name": "order_update",
            "language": "en_US",
            "status": "APPROVED",
            "category": "UTILITY",
            "components": [{"type": "BODY", "text": "Your order is on its way."}],
        }
    )


# Authentication --------------------------------------------------------
@pytest.mark.asyncio
async def test_401_without_key(client):
    assert (await client.get("/admin/templates")).status_code == 401
    wrong = await client.get("/admin/templates", headers={"X-API-Key": "nope"})
    assert wrong.status_code == 401


@pytest.mark.asyncio
async def test_401_on_every_route_without_key(client):
    for method, path in (
        ("post", "/admin/templates/sync"),
        ("post", "/admin/contacts/import"),
        ("post", "/admin/campaigns"),
        ("post", "/admin/campaigns/abc/dry-run"),
        ("post", "/admin/campaigns/abc/start"),
        ("post", "/admin/campaigns/abc/pause"),
        ("post", "/admin/campaigns/abc/cancel"),
        ("get", "/admin/campaigns/abc/report"),
        ("post", "/admin/send-test"),
    ):
        response = await client.request(method, path)
        assert response.status_code == 401, path


@pytest.mark.asyncio
async def test_503_when_key_not_configured(client, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "")
    response = await client.get("/admin/templates", headers=HEADERS)
    assert response.status_code == 503
    # An empty header must not match an empty key either.
    response = await client.get("/admin/templates", headers={"X-API-Key": ""})
    assert response.status_code == 503


# Templates -------------------------------------------------------------
@pytest.mark.asyncio
async def test_templates_sync_then_list(client, fake_meta):
    await make_template(fake_meta)
    synced = await client.post("/admin/templates/sync", headers=HEADERS)
    assert synced.status_code == 200
    assert synced.json()["synced"] == 1
    listed = await client.get("/admin/templates", headers=HEADERS)
    names = [(t["name"], t["language"], t["status"]) for t in listed.json()["templates"]]
    assert names == [("order_update", "en_US", "APPROVED")]


@pytest.mark.asyncio
async def test_create_template_validation_error_never_reaches_meta(client, fake_meta):
    response = await client.post(
        "/admin/templates", headers=HEADERS, json={"name": "Bad Name"}
    )
    assert response.status_code == 422
    assert fake_meta.requests == []


@pytest.mark.asyncio
async def test_create_template_submits_to_meta(client, fake_meta):
    spec = {
        "name": "shipping_update",
        "language": "en_US",
        "category": "UTILITY",
        "components": [
            {
                "type": "BODY",
                "text": "Your order {{1}} has shipped.",
                "example": {"body_text": [["A1001"]]},
            }
        ],
    }
    response = await client.post("/admin/templates", headers=HEADERS, json=spec)
    assert response.status_code == 201, response.text
    assert len(fake_meta.calls("templates_post")) == 1


# Contacts --------------------------------------------------------------
@pytest.mark.asyncio
async def test_csv_import_accepts_evidence_and_rejects_the_rest(client, mongo):
    text = CSV_HEADER + GOOD_ROW + NO_EVIDENCE_ROW
    response = await client.post(
        "/admin/contacts/import", headers=HEADERS, files=csv_upload(text)
    )
    assert response.status_code == 200
    body = response.json()
    assert body["accepted"] == 1
    assert [r["row"] for r in body["rejected"]] == [3]
    assert await mongo[COL_CONTACTS].count_documents({}) == 1


@pytest.mark.asyncio
async def test_csv_import_rejects_empty_binary_and_oversize(client, mongo, monkeypatch):
    empty = await client.post(
        "/admin/contacts/import", headers=HEADERS, files=csv_upload("  \n")
    )
    assert empty.status_code == 400
    binary = await client.post(
        "/admin/contacts/import",
        headers=HEADERS,
        files={"file": ("c.csv", b"\xff\xfe\x00\x80", "text/csv")},
    )
    assert binary.status_code == 400
    monkeypatch.setattr("app.routers.admin.MAX_CSV_BYTES", 10)
    big = await client.post(
        "/admin/contacts/import", headers=HEADERS, files=csv_upload(CSV_HEADER + GOOD_ROW)
    )
    assert big.status_code == 413
    assert await mongo[COL_CONTACTS].count_documents({}) == 0


@pytest.mark.asyncio
async def test_csv_body_that_looks_like_a_path_is_not_read_as_a_file(client, tmp_path):
    secret = tmp_path / "secret.csv"
    secret.write_text(CSV_HEADER + GOOD_ROW, encoding="utf-8")
    response = await client.post(
        "/admin/contacts/import", headers=HEADERS, files=csv_upload(str(secret))
    )
    assert response.status_code == 200
    assert response.json()["accepted"] == 0


# Campaigns -------------------------------------------------------------
async def create_ready_campaign(client, fake_meta):
    await make_template(fake_meta)
    await client.post("/admin/templates/sync", headers=HEADERS)
    await client.post(
        "/admin/contacts/import", headers=HEADERS, files=csv_upload(CSV_HEADER + GOOD_ROW)
    )
    fake_meta.requests.clear()
    created = await client.post(
        "/admin/campaigns",
        headers=HEADERS,
        json={"name": "May update", "template_name": "order_update"},
    )
    assert created.status_code == 201
    return created.json()["campaign_id"]


@pytest.mark.asyncio
async def test_dry_run_never_reaches_meta(client, fake_meta):
    campaign_id = await create_ready_campaign(client, fake_meta)
    response = await client.post(
        f"/admin/campaigns/{campaign_id}/dry-run", headers=HEADERS
    )
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["eligible"] == 1
    assert fake_meta.requests == []
    assert fake_meta.sent_messages == []


@pytest.mark.asyncio
async def test_campaign_lifecycle(client, fake_meta):
    campaign_id = await create_ready_campaign(client, fake_meta)
    started = await client.post(f"/admin/campaigns/{campaign_id}/start", headers=HEADERS)
    assert started.status_code == 200
    assert started.json() == {"status": "running", "added": 1, "existing": 0}
    paused = await client.post(f"/admin/campaigns/{campaign_id}/pause", headers=HEADERS)
    assert paused.json() == {"status": "paused"}
    report = await client.get(f"/admin/campaigns/{campaign_id}/report", headers=HEADERS)
    assert report.status_code == 200
    assert report.json()["by_state"] == {"queued": 1}
    assert report.json()["status"] == "paused"
    cancelled = await client.post(
        f"/admin/campaigns/{campaign_id}/cancel", headers=HEADERS
    )
    assert cancelled.json() == {"status": "cancelled", "cancelled_recipients": 1}
    again = await client.post(f"/admin/campaigns/{campaign_id}/start", headers=HEADERS)
    assert again.status_code == 409
    assert fake_meta.requests == []


@pytest.mark.asyncio
async def test_unknown_campaign_is_404(client):
    missing = "64b7f0c2a1b2c3d4e5f60718"
    for method, suffix in (
        ("post", "dry-run"),
        ("post", "start"),
        ("post", "pause"),
        ("post", "cancel"),
        ("get", "report"),
    ):
        response = await client.request(
            method, f"/admin/campaigns/{missing}/{suffix}", headers=HEADERS
        )
        assert response.status_code == 404, suffix


@pytest.mark.asyncio
async def test_campaign_create_validation(client):
    response = await client.post(
        "/admin/campaigns", headers=HEADERS, json={"name": "x", "template_name": " "}
    )
    assert response.status_code == 422
    response = await client.post(
        "/admin/campaigns",
        headers=HEADERS,
        json={
            "name": "x",
            "template_name": "t",
            "audience": {"$where": "sleep(1000)"},
        },
    )
    assert response.status_code == 422


# Test send -------------------------------------------------------------
@pytest.mark.asyncio
async def test_send_test_refused_while_outbound_disabled(client, fake_meta, monkeypatch):
    monkeypatch.setattr(settings, "OUTBOUND_ENABLED", False)
    monkeypatch.setattr(settings, "TEST_SEND_ALLOWLIST", "+919876543210")
    response = await client.post(
        "/admin/send-test",
        headers=HEADERS,
        json={"to": "+919876543210", "template": "hello_world", "language": "en_US"},
    )
    assert response.status_code == 409
    assert fake_meta.requests == []


@pytest.mark.asyncio
async def test_send_test_refused_for_number_outside_allowlist(
    client, fake_meta, monkeypatch
):
    monkeypatch.setattr(settings, "OUTBOUND_ENABLED", True)
    monkeypatch.setattr(settings, "TEST_SEND_ALLOWLIST", "+919876543210")
    response = await client.post(
        "/admin/send-test",
        headers=HEADERS,
        json={"to": "+919999999999", "template": "hello_world"},
    )
    assert response.status_code == 403
    assert fake_meta.requests == []


@pytest.mark.asyncio
async def test_send_test_to_allowlisted_number(client, fake_meta, monkeypatch, mongo):
    monkeypatch.setattr(settings, "OUTBOUND_ENABLED", True)
    monkeypatch.setattr(settings, "TEST_SEND_ALLOWLIST", "+919876543210, +14155550123")
    response = await client.post(
        "/admin/send-test",
        headers=HEADERS,
        json={
            "to": "+91 98765 43210",
            "template": "order_update",
            "language": "en_US",
            "params": ["A1001"],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["wamid"].startswith("wamid.")
    assert body["to"].endswith("3210") and "9876543210" not in body["to"]
    sent = fake_meta.sent_messages
    assert len(sent) == 1
    assert sent[0]["to"] == "919876543210"
    assert sent[0]["template"]["name"] == "order_update"
    assert sent[0]["template"]["components"][0]["parameters"] == [
        {"type": "text", "text": "A1001"}
    ]
    assert await mongo[COL_MESSAGES].count_documents({}) == 0


@pytest.mark.asyncio
async def test_send_test_meta_error_is_502(client, fake_meta, monkeypatch):
    monkeypatch.setattr(settings, "OUTBOUND_ENABLED", True)
    monkeypatch.setattr(settings, "TEST_SEND_ALLOWLIST", "+919876543210")
    fake_meta.queue_response(
        "messages", 400, fake_meta.error_body(132001, "Template does not exist")
    )
    response = await client.post(
        "/admin/send-test",
        headers=HEADERS,
        json={"to": "+919876543210", "template": "missing"},
    )
    assert response.status_code == 502
    assert response.json()["detail"]["meta_code"] == 132001
