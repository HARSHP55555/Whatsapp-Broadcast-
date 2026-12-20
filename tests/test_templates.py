"""Template management against the fake Meta server."""
import copy
import json
from pathlib import Path

import pytest

from app.config import settings
from app.models.schemas import COL_TEMPLATES
from app.services import templates
from app.services.database import Database
from app.services.templates import TemplateValidationError

FIXTURES = Path(__file__).parent / "fixtures" / "meta"


def load_change(name: str):
    payload = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    change = payload["entry"][0]["changes"][0]
    return change["field"], change["value"]


def positional_spec(**overrides):
    spec = {
        "name": "order_update",
        "language": "en_US",
        "category": "UTILITY",
        "components": [
            {
                "type": "BODY",
                "text": "Hi {{1}}, your order {{2}} shipped.",
                "example": {"body_text": [["Asha", "A-100"]]},
            }
        ],
    }
    spec.update(overrides)
    return spec


def named_spec():
    return {
        "name": "named_update",
        "language": "en_US",
        "category": "MARKETING",
        "components": [
            {
                "type": "HEADER",
                "format": "TEXT",
                "text": "Hello {{first_name}}",
                "example": {
                    "header_text_named_params": [
                        {"param_name": "first_name", "example": "Asha"}
                    ]
                },
            },
            {
                "type": "BODY",
                "text": "Order {{order_number}} is on its way, {{first_name}}.",
                "example": {
                    "body_text_named_params": [
                        {"param_name": "order_number", "example": "A-100"},
                        {"param_name": "first_name", "example": "Asha"},
                    ]
                },
            },
            {
                "type": "BUTTONS",
                "buttons": [
                    {"type": "QUICK_REPLY", "text": "Stop"},
                    {
                        "type": "URL",
                        "text": "Track",
                        "url": "https://example.com/track/{{1}}",
                        "example": ["https://example.com/track/A-100"],
                    },
                ],
            },
        ],
    }


@pytest.fixture
def alerts(monkeypatch):
    sent = []

    async def fake_alert(severity, title, detail=""):
        sent.append((severity, title, detail))

    monkeypatch.setattr(templates, "send_alert", fake_alert)
    return sent


def stored(name, language):
    return Database.collection(COL_TEMPLATES).find_one(
        {"name": name, "language": language}
    )


# --- spec validation -------------------------------------------------------


def test_build_positional_request():
    body = templates.build_template_request(positional_spec())
    assert body["category"] == "UTILITY"
    assert body["parameter_format"] == "POSITIONAL"
    assert body["components"][0]["example"] == {"body_text": [["Asha", "A-100"]]}


def test_build_named_request_with_header_and_buttons():
    body = templates.build_template_request(named_spec())
    assert body["parameter_format"] == "NAMED"
    header, body_comp, buttons = body["components"]
    assert header["example"]["header_text_named_params"][0]["param_name"] == "first_name"
    assert [p["param_name"] for p in body_comp["example"]["body_text_named_params"]] == [
        "order_number",
        "first_name",
    ]
    assert buttons["buttons"][1]["example"] == ["https://example.com/track/A-100"]


def test_build_image_header_needs_handle():
    spec = positional_spec()
    spec["components"].insert(0, {"type": "HEADER", "format": "IMAGE"})
    with pytest.raises(TemplateValidationError, match="header_handle"):
        templates.build_template_request(spec)
    spec["components"][0]["example"] = {"header_handle": ["4:abc"]}
    built = templates.build_template_request(spec)
    assert built["components"][0] == {
        "type": "HEADER",
        "format": "IMAGE",
        "example": {"header_handle": ["4:abc"]},
    }


def _spec_with(component):
    spec = positional_spec()
    spec["components"].append(component)
    return spec


@pytest.mark.parametrize(
    "spec, message",
    [
        (_spec_with({"type": "FOOTER", "text": "bye"}), "Unsupported template component.*FOOTER"),
        (_spec_with({"type": "CAROUSEL"}), "Unsupported template component.*CAROUSEL"),
        (
            _spec_with({"type": "HEADER", "format": "VIDEO"}),
            "Unsupported header format",
        ),
        (
            _spec_with(
                {"type": "BUTTONS", "buttons": [{"type": "PHONE_NUMBER", "text": "Call"}]}
            ),
            "Unsupported button type PHONE_NUMBER",
        ),
        (
            _spec_with(
                {"type": "BUTTONS", "buttons": [{"type": "COPY_CODE", "text": "Copy"}]}
            ),
            "Unsupported button type COPY_CODE",
        ),
        (positional_spec(category="AUTHENTICATION"), "AUTHENTICATION"),
        (positional_spec(category="promo"), "Category must be"),
        (positional_spec(name="Order-Update"), "lowercase letters"),
        (positional_spec(name=""), "lowercase letters"),
        (positional_spec(language="english"), "Language must look like"),
        (positional_spec(components=[]), "non-empty components"),
        (
            positional_spec(components=[{"type": "HEADER", "format": "TEXT", "text": "x"}]),
            "needs a BODY",
        ),
    ],
)
def test_unsupported_or_invalid_specs_are_rejected(spec, message):
    with pytest.raises(TemplateValidationError, match=message):
        templates.build_template_request(spec)


@pytest.mark.parametrize(
    "body, message",
    [
        ({"type": "BODY", "text": "Hi {{1}}"}, "example values are required"),
        (
            {"type": "BODY", "text": "Hi {{1}} {{2}}", "example": {"body_text": [["a"]]}},
            "exactly 2",
        ),
        (
            {"type": "BODY", "text": "Hi {{1}} {{3}}", "example": {"body_text": [["a", "b"]]}},
            "in order",
        ),
        (
            {"type": "BODY", "text": "Hi {{1}} {{name}}", "example": {"body_text": [["a", "b"]]}},
            "all positional",
        ),
        (
            {"type": "BODY", "text": "Hi {{Name}}", "example": {}},
            "all positional",
        ),
        (
            {
                "type": "BODY",
                "text": "Hi {{name}}",
                "example": {"body_text_named_params": [{"param_name": "other", "example": "x"}]},
            },
            "each named variable",
        ),
        ({"type": "BODY", "text": ""}, "Body text"),
        ({"type": "BODY", "text": "x" * 1025}, "longer than 1024"),
    ],
)
def test_body_validation(body, message):
    spec = positional_spec(components=[body])
    with pytest.raises(TemplateValidationError, match=message):
        templates.build_template_request(spec)


@pytest.mark.parametrize(
    "button, message",
    [
        ({"type": "URL", "text": "Go", "url": "http://example.com"}, "https://"),
        ({"type": "URL", "text": "Go", "url": "https://e.com/{{2}}", "example": ["https://e.com/a"]}, "one variable"),
        ({"type": "URL", "text": "Go", "url": "https://e.com/{{1}}"}, "needs example"),
        ({"type": "QUICK_REPLY", "text": "x" * 26}, "longer than 25"),
    ],
)
def test_button_validation(button, message):
    spec = _spec_with({"type": "BUTTONS", "buttons": [button]})
    with pytest.raises(TemplateValidationError, match=message):
        templates.build_template_request(spec)


def test_parameter_format_mismatch_is_rejected():
    with pytest.raises(TemplateValidationError, match="parameter_format"):
        templates.build_template_request(positional_spec(parameter_format="NAMED"))


def test_language_defaults_and_is_normalized(monkeypatch):
    monkeypatch.setattr(settings, "DEFAULT_TEMPLATE_LANGUAGE", "en_GB")
    spec = positional_spec()
    del spec["language"]
    assert templates.build_template_request(spec)["language"] == "en_GB"
    assert templates.build_template_request(positional_spec(language="pt-BR"))["language"] == "pt_BR"


# --- create, status, delete --------------------------------------------------


@pytest.mark.asyncio
async def test_create_template_posts_and_stores(fake_meta):
    result = await templates.create_template(named_spec())

    assert result["status"] == "PENDING"
    assert result["category"] == "marketing"
    call = fake_meta.calls("templates_post")[0]
    assert call.path.endswith(f"/{settings.WHATSAPP_BUSINESS_ACCOUNT_ID}/message_templates")
    assert call.json["parameter_format"] == "NAMED"
    assert call.json["category"] == "MARKETING"
    doc = await stored("named_update", "en_US")
    assert doc["template_id"] == result["template_id"]
    assert doc["variables"] == ["order_number", "first_name"]
    assert doc["header_variables"] == ["first_name"]
    assert doc["buttons"][1]["variables"] == ["1"]


@pytest.mark.asyncio
async def test_create_template_rejects_unsupported_without_calling_meta(fake_meta):
    spec = positional_spec()
    spec["components"].append({"type": "FOOTER", "text": "bye"})
    with pytest.raises(TemplateValidationError, match="FOOTER"):
        await templates.create_template(spec)
    assert fake_meta.calls("templates_post") == []
    assert await stored("order_update", "en_US") is None


@pytest.mark.asyncio
async def test_create_template_surfaces_meta_error(fake_meta):
    from app.services.whatsapp import WhatsAppAPIError

    fake_meta.queue_response("templates_post", 400, fake_meta.error_body(100, "Invalid"))
    with pytest.raises(WhatsAppAPIError) as caught:
        await templates.create_template(positional_spec())
    assert caught.value.code == 100
    assert await stored("order_update", "en_US") is None


@pytest.mark.asyncio
async def test_get_template_status_refreshes_local_copy(fake_meta, alerts):
    fake_meta.templates.append(
        {
            "id": "t1",
            "name": "order_update",
            "language": "en_US",
            "status": "PAUSED",
            "category": "UTILITY",
            "quality_score": {"score": "RED"},
            "components": [{"type": "BODY", "text": "Hi {{1}}"}],
        }
    )
    result = await templates.get_template_status("order_update", "en_US")
    assert result["status"] == "PAUSED"
    assert result["quality"] == "RED"
    assert (await stored("order_update", "en_US"))["status"] == "PAUSED"
    assert [a[1] for a in alerts] == ["WhatsApp template PAUSED"]
    assert await templates.get_template_status("missing_one", "en_US") is None


@pytest.mark.asyncio
async def test_delete_template_all_languages_and_one(fake_meta):
    for language in ("en_US", "hi"):
        fake_meta.templates.append(
            {"id": f"id-{language}", "name": "order_update", "language": language,
             "status": "APPROVED", "category": "UTILITY", "components": []}
        )
    await templates.sync_templates()

    assert await templates.delete_template("order_update", "hi") is True
    call = fake_meta.calls("templates_delete")[0]
    assert call.query == {"name": "order_update", "hsm_id": "id-hi"}
    assert (await stored("order_update", "hi"))["status"] == "DELETED"
    assert (await stored("order_update", "en_US"))["status"] == "APPROVED"

    assert await templates.delete_template("order_update") is True
    assert fake_meta.calls("templates_delete")[1].query == {"name": "order_update"}
    assert (await stored("order_update", "en_US"))["status"] == "DELETED"


@pytest.mark.asyncio
async def test_delete_unknown_language_is_an_error(fake_meta):
    with pytest.raises(TemplateValidationError, match="not found"):
        await templates.delete_template("nothing", "en_US")
    assert fake_meta.calls("templates_delete") == []


@pytest.mark.asyncio
async def test_delete_reports_meta_failure(fake_meta):
    fake_meta.queue_response("templates_delete", 200, {"success": False})
    assert await templates.delete_template("order_update") is False


# --- upload --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upload_header_media_uses_resumable_upload(fake_meta, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "WHATSAPP_APP_ID", fake_meta.app_id)
    image = tmp_path / "banner.png"
    image.write_bytes(b"\x89PNG-bytes")

    handle = await templates.upload_header_media(str(image))

    assert handle.startswith("4:FAKEHANDLE")
    start = fake_meta.calls("uploads")[0]
    assert start.path.endswith(f"/{fake_meta.app_id}/uploads")
    assert start.query == {
        "file_name": "banner.png",
        "file_length": str(len(b"\x89PNG-bytes")),
        "file_type": "image/png",
    }
    upload = fake_meta.calls("upload_session")[0]
    headers = {k.lower(): v for k, v in upload.headers.items()}
    assert headers["authorization"] == f"OAuth {settings.WHATSAPP_API_TOKEN}"
    assert headers["file_offset"] == "0"
    assert upload.body == b"\x89PNG-bytes"


@pytest.mark.asyncio
async def test_upload_header_media_validation(fake_meta, monkeypatch, tmp_path):
    document = tmp_path / "doc.pdf"
    document.write_bytes(b"x")
    monkeypatch.setattr(settings, "WHATSAPP_APP_ID", "")
    with pytest.raises(TemplateValidationError, match="WHATSAPP_APP_ID"):
        await templates.upload_header_media(str(document))
    monkeypatch.setattr(settings, "WHATSAPP_APP_ID", fake_meta.app_id)
    with pytest.raises(TemplateValidationError, match="image"):
        await templates.upload_header_media(str(document))
    assert fake_meta.calls("uploads") == []


# --- sync ------------------------------------------------------------------------


def remote(name, language="en_US", status="APPROVED", **extra):
    item = {
        "id": f"id-{name}-{language}",
        "name": name,
        "language": language,
        "status": status,
        "category": "MARKETING",
        "components": [{"type": "BODY", "text": "Hi {{1}}"}],
    }
    item.update(extra)
    return item


@pytest.mark.asyncio
async def test_sync_follows_pages_and_upserts(fake_meta):
    pages = {
        None: ([remote("one"), remote("two", "hi")], "CURSOR2"),
        "CURSOR2": ([remote("three")], None),
    }

    async def handler(request):
        items, after = pages[request.query.get("after")]
        paging = {"cursors": {"after": after}, "next": "https://next"} if after else {}
        return 200, {"data": items, "paging": paging}

    fake_meta.set_handler("templates_get", handler)

    assert await templates.sync_templates() == {"synced": 3, "marked_deleted": 0}
    assert await Database.collection(COL_TEMPLATES).count_documents({}) == 3
    assert len(fake_meta.calls("templates_get")) == 2

    # Syncing again updates in place rather than duplicating.
    await templates.sync_templates()
    assert await Database.collection(COL_TEMPLATES).count_documents({}) == 3


@pytest.mark.asyncio
async def test_sync_extracts_variables_and_format(fake_meta):
    fake_meta.templates.extend(
        [
            remote(
                "positional_one",
                parameter_format="POSITIONAL",
                components=[
                    {"type": "HEADER", "format": "IMAGE"},
                    {"type": "BODY", "text": "Hi {{1}}, code {{2}}"},
                    {
                        "type": "BUTTONS",
                        "buttons": [
                            {"type": "QUICK_REPLY", "text": "Stop"},
                            {"type": "URL", "text": "Open", "url": "https://e.com/{{1}}"},
                        ],
                    },
                ],
            ),
            remote(
                "named_one",
                parameter_format="NAMED",
                quality_score={"score": "YELLOW"},
                components=[{"type": "BODY", "text": "Hi {{first_name}}, {{order_id}}"}],
            ),
        ]
    )
    await templates.sync_templates()

    positional = await stored("positional_one", "en_US")
    assert positional["parameter_format"] == "POSITIONAL"
    assert positional["variables"] == ["1", "2"]
    assert positional["header_format"] == "IMAGE"
    assert positional["buttons"][1] == {
        "index": 1, "type": "URL", "text": "Open", "variables": ["1"],
    }
    assert positional["category"] == "marketing"
    assert positional["status"] == "APPROVED"
    named = await stored("named_one", "en_US")
    assert named["parameter_format"] == "NAMED"
    assert named["variables"] == ["first_name", "order_id"]
    assert named["quality"] == "YELLOW"


@pytest.mark.asyncio
async def test_sync_infers_format_when_meta_omits_it(fake_meta):
    fake_meta.templates.append(
        remote("old_one", components=[{"type": "BODY", "text": "Hi {{name}}"}])
    )
    await templates.sync_templates()
    assert (await stored("old_one", "en_US"))["parameter_format"] == "NAMED"


@pytest.mark.asyncio
async def test_sync_marks_missing_templates_deleted_and_alerts(fake_meta, alerts):
    fake_meta.templates.extend([remote("keep"), remote("gone")])
    await templates.sync_templates()
    fake_meta.templates = [remote("keep", status="DISABLED")]

    result = await templates.sync_templates()

    assert result == {"synced": 1, "marked_deleted": 1}
    assert (await stored("gone", "en_US"))["status"] == "DELETED"
    assert (await stored("keep", "en_US"))["status"] == "DISABLED"
    assert [(a[0], a[1]) for a in alerts] == [("error", "WhatsApp template DISABLED")]
    # Unchanged status on the next sync does not alert again.
    await templates.sync_templates()
    assert len(alerts) == 1


# --- webhook events -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_status_event_rejected_updates_and_alerts(alerts):
    field, value = load_change("template_status_update.json")

    await templates.handle_template_event(field, value)

    doc = await stored("abandoned_cart", "en_US")
    assert doc["status"] == "REJECTED"
    assert doc["template_id"] == "1689556908129835"
    assert doc["category"] == "marketing"
    assert doc["rejected_reason"] == "INVALID_FORMAT"
    assert "recommendation" in doc["rejection_info"]
    assert len(alerts) == 1
    severity, title, detail = alerts[0]
    assert title == "WhatsApp template REJECTED"
    assert "abandoned_cart" in detail and "INVALID_FORMAT" in detail


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event, status, alerted",
    [
        ("APPROVED", "APPROVED", False),
        ("PAUSED", "PAUSED", True),
        ("DISABLED", "DISABLED", True),
        ("PENDING", "PENDING", False),
        ("REINSTATED", "APPROVED", False),
    ],
)
async def test_status_events_set_status_and_alert_only_when_needed(
    alerts, event, status, alerted
):
    value = {
        "event": event,
        "message_template_id": 1,
        "message_template_name": "t",
        "message_template_language": "en-US",
        "reason": "NONE",
    }
    await templates.handle_template_event("message_template_status_update", value)

    assert (await stored("t", "en_US"))["status"] == status
    assert bool(alerts) is alerted


@pytest.mark.asyncio
async def test_flagged_keeps_status_and_sets_flag(alerts):
    base = {"message_template_id": 1, "message_template_name": "t", "message_template_language": "en"}
    await templates.handle_template_event(
        "message_template_status_update", {**base, "event": "APPROVED"}
    )
    await templates.handle_template_event(
        "message_template_status_update", {**base, "event": "FLAGGED"}
    )
    doc = await stored("t", "en")
    assert doc["status"] == "APPROVED" and doc["flagged"] is True
    assert alerts == []


@pytest.mark.asyncio
async def test_paused_event_includes_pause_title(alerts):
    value = {
        "event": "PAUSED",
        "message_template_id": 5,
        "message_template_name": "t",
        "message_template_language": "en_US",
        "reason": "NONE",
        "other_info": {"title": "FIRST_PAUSE", "description": "paused"},
    }
    await templates.handle_template_event("message_template_status_update", value)
    assert "FIRST_PAUSE" in alerts[0][2]
    assert (await stored("t", "en_US"))["other_info"]["title"] == "FIRST_PAUSE"


@pytest.mark.asyncio
async def test_quality_event_updates_quality_without_alert(alerts):
    field, value = load_change("template_quality_update.json")
    await templates.handle_template_event(field, copy.deepcopy(value))

    doc = await stored("welcome_template", "en_US")
    assert doc["quality"] == "YELLOW"
    assert doc["previous_quality"] == "GREEN"
    assert doc["template_id"] == "806312974732579"
    assert alerts == []


@pytest.mark.asyncio
async def test_event_keeps_fields_from_earlier_sync(fake_meta):
    fake_meta.templates.append(remote("order_update"))
    await templates.sync_templates()

    await templates.handle_template_event(
        "message_template_quality_update",
        {
            "new_quality_score": "RED",
            "previous_quality_score": "GREEN",
            "message_template_id": 9,
            "message_template_name": "order_update",
            "message_template_language": "en-US",
        },
    )
    doc = await stored("order_update", "en_US")
    assert doc["quality"] == "RED"
    assert doc["variables"] == ["1"]
    assert await Database.collection(COL_TEMPLATES).count_documents({}) == 1


@pytest.mark.asyncio
async def test_unknown_field_and_incomplete_events_are_ignored(alerts):
    await templates.handle_template_event("something_else", {"event": "PAUSED"})
    await templates.handle_template_event(
        "message_template_status_update", {"event": "PAUSED"}
    )
    assert await Database.collection(COL_TEMPLATES).count_documents({}) == 0
    assert alerts == []
