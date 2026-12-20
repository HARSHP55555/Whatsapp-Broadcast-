"""Payload builder and send gate. Pure functions, no database."""
from datetime import timedelta

import pytest

from app.config import settings
from app.services.outbound import (
    ParamError,
    build_components,
    build_template_payload,
    check_eligibility,
    extract_placeholders,
)
from app.utils.clock import utcnow


def make_template(
    name="promo",
    language="en_US",
    category="MARKETING",
    status="APPROVED",
    body="Hi {{1}}, your code is {{2}}",
    header=None,
    buttons=None,
):
    components = []
    if header:
        components.append({"type": "HEADER", **header})
    components.append({"type": "BODY", "text": body})
    if buttons:
        components.append({"type": "BUTTONS", "buttons": buttons})
    return {
        "name": name,
        "language": language,
        "category": category,
        "status": status,
        "components": components,
    }


def make_contact(
    phone="+919876543210",
    categories=("marketing", "utility"),
    **overrides,
):
    contact = {
        "phone_e164": phone,
        "name": "Asha",
        "language": "en_US",
        "opt_in": {"status": "opted_in", "categories": list(categories)},
    }
    contact.update(overrides)
    return contact


def test_extract_placeholders_positional_and_named():
    assert extract_placeholders("Hi {{1}} and {{ 2 }}, {{1}}") == ["1", "2"]
    assert extract_placeholders("{{first_name}} {{order_number}}") == [
        "first_name",
        "order_number",
    ]
    assert extract_placeholders(None) == []


def test_positional_payload_matches_meta_example():
    """Shape of Meta's documented template message with an image header."""
    template = make_template(
        name="order_confirmation",
        category="UTILITY",
        body="Thanks {{1}}, order {{2}} is confirmed",
        header={"format": "IMAGE"},
    )
    payload = build_template_payload(
        make_contact(),
        template,
        {
            "header": "https://example.com/banner.png",
            "body": ["Pablo", "566701"],
        },
        "c1",
        "r1",
    )
    assert payload == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": "919876543210",
        "type": "template",
        "template": {
            "name": "order_confirmation",
            "language": {"code": "en_US"},
            "components": [
                {
                    "type": "header",
                    "parameters": [
                        {
                            "type": "image",
                            "image": {"link": "https://example.com/banner.png"},
                        }
                    ],
                },
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": "Pablo"},
                        {"type": "text", "text": "566701"},
                    ],
                },
            ],
        },
        "biz_opaque_callback_data": "c1:r1",
    }


def test_named_payload_matches_meta_example():
    template = make_template(body="Hello {{first_name}}, order {{order_number}}")
    payload = build_template_payload(
        make_contact(),
        template,
        {"body": {"first_name": "Jessica", "order_number": "SKBUP2-4CPIG9"}},
        "c1",
        "r1",
    )
    assert payload["template"]["components"] == [
        {
            "type": "body",
            "parameters": [
                {"type": "text", "parameter_name": "first_name", "text": "Jessica"},
                {
                    "type": "text",
                    "parameter_name": "order_number",
                    "text": "SKBUP2-4CPIG9",
                },
            ],
        }
    ]


def test_named_parameters_accept_a_list_in_placeholder_order():
    template = make_template(body="{{b_name}} then {{a_name}}")
    components = build_components(template, {"body": ["one", "two"]})
    names = [p["parameter_name"] for p in components[0]["parameters"]]
    assert names == ["b_name", "a_name"]


def test_url_button_suffix_and_quick_reply_payload():
    template = make_template(
        body="Offer",
        buttons=[
            {"type": "QUICK_REPLY", "text": "Shop now"},
            {"type": "URL", "text": "Open", "url": "https://shop.example/{{1}}"},
            {"type": "PHONE_NUMBER", "text": "Call", "phone_number": "+15550001"},
        ],
    )
    components = build_components(
        template, {"buttons": {"0": "shop_now", "1": "summer-sale"}}
    )
    assert components == [
        {
            "type": "button",
            "sub_type": "quick_reply",
            "index": "0",
            "parameters": [{"type": "payload", "payload": "shop_now"}],
        },
        {
            "type": "button",
            "sub_type": "url",
            "index": "1",
            "parameters": [{"type": "text", "text": "summer-sale"}],
        },
    ]


def test_url_button_without_suffix_is_rejected():
    template = make_template(
        body="Offer",
        buttons=[{"type": "URL", "text": "Open", "url": "https://x.example/{{1}}"}],
    )
    with pytest.raises(ParamError):
        build_components(template, {})


def test_static_url_button_needs_no_parameter():
    template = make_template(
        body="Offer",
        buttons=[{"type": "URL", "text": "Open", "url": "https://x.example/sale"}],
    )
    assert build_components(template, {}) == []


@pytest.mark.parametrize(
    "params",
    [
        {"body": ["only one"]},
        {"body": ["a", "b", "c"]},
        {"body": {"1": "a"}},
        {"body": ["a", ""]},
        {},
    ],
)
def test_parameter_count_mismatch_is_rejected(params):
    with pytest.raises(ParamError):
        build_components(make_template(), params)


def test_params_for_a_body_without_placeholders_are_rejected():
    template = make_template(body="No variables")
    assert build_components(template, {}) == []
    with pytest.raises(ParamError):
        build_components(template, {"body": ["extra"]})


def test_newlines_and_runs_of_spaces_are_cleaned():
    components = build_components(
        make_template(body="{{1}}"), {"body": ["line one\nline two     end"]}
    )
    assert components[0]["parameters"][0]["text"] == "line one line two   end"


def test_image_header_requires_https_link():
    template = make_template(body="x", header={"format": "IMAGE"})
    with pytest.raises(ParamError):
        build_components(template, {"header": "http://example.com/a.png"})
    with pytest.raises(ParamError):
        build_components(template, {})
    media = build_components(template, {"header": {"id": "12345"}})
    assert media[0]["parameters"][0] == {"type": "image", "image": {"id": "12345"}}


def test_unsupported_header_and_button_types_are_rejected():
    video = make_template(body="x", header={"format": "VIDEO"})
    with pytest.raises(ParamError):
        build_components(video, {})
    copy_code = make_template(
        body="x", buttons=[{"type": "COPY_CODE", "example": "A1"}]
    )
    with pytest.raises(ParamError):
        build_components(copy_code, {})


def test_invalid_phone_raises_value_error():
    with pytest.raises(ValueError):
        build_template_payload(
            make_contact(phone="12345"), make_template(), {"body": ["a", "b"]}, "c", "r"
        )


# Eligibility -----------------------------------------------------------

PARAMS = {"body": ["Asha", "A1"]}


def eligible(contact=None, template=None, params=PARAMS, now=None):
    return check_eligibility(
        contact or make_contact(),
        template or make_template(),
        now or utcnow(),
        params,
    )


def test_eligible_contact_passes():
    assert eligible() == (True, "")


def test_contact_without_opt_in_is_blocked():
    contact = make_contact()
    contact["opt_in"] = {"status": "pending", "categories": ["marketing"]}
    assert eligible(contact) == (False, "not_opted_in")
    assert eligible(make_contact(opt_in=None)) == (False, "not_opted_in")


def test_contact_without_opt_in_for_the_template_category_is_blocked():
    contact = make_contact(categories=("utility",))
    assert eligible(contact) == (False, "not_opted_in_category")
    # The same contact may receive a utility template.
    assert eligible(contact, make_template(category="UTILITY")) == (True, "")


def test_suppressed_and_opted_out_contacts_are_blocked():
    assert eligible(make_contact(suppressed=True)) == (False, "suppressed")
    opted_out = make_contact(opt_out={"scope": "all"})
    assert eligible(opted_out) == (False, "suppressed")


def test_marketing_scope_opt_out_still_allows_utility():
    contact = make_contact(opt_out={"scope": "marketing"})
    assert eligible(contact) == (False, "suppressed")
    utility = make_template(category="UTILITY")
    assert eligible(contact, utility) == (True, "")


def test_marketing_block_until_is_honored_against_now():
    now = utcnow()
    contact = make_contact(marketing_blocked_until=now + timedelta(hours=2))
    assert eligible(contact, now=now) == (False, "marketing_blocked")
    assert eligible(contact, now=now + timedelta(hours=3)) == (True, "")
    # Blocks marketing only.
    assert eligible(contact, make_template(category="UTILITY"), now=now) == (True, "")


def test_us_numbers_blocked_for_marketing(monkeypatch):
    contact = make_contact(phone="+14155550123")
    assert eligible(contact) == (False, "us_marketing_blocked")
    assert eligible(contact, make_template(category="UTILITY")) == (True, "")
    monkeypatch.setattr(settings, "BLOCK_MARKETING_TO_US_NUMBERS", False)
    assert eligible(contact) == (True, "")


@pytest.mark.parametrize(
    "template, reason",
    [
        (None, "template_missing"),
        (make_template(language=""), "language_missing"),
        (make_template(status="PENDING"), "template_not_approved"),
        (make_template(status="REJECTED"), "template_not_approved"),
        (make_template(status="DISABLED"), "template_not_approved"),
        (make_template(status="PAUSED"), "template_paused"),
        (make_template(category="OTHER"), "template_category_unknown"),
    ],
)
def test_template_state_blocks_send(template, reason):
    assert check_eligibility(make_contact(), template, utcnow(), PARAMS) == (
        False,
        reason,
    )


def test_invalid_phone_is_blocked():
    assert eligible(make_contact(phone="not-a-number")) == (False, "invalid_phone")
    assert eligible(make_contact(phone=None)) == (False, "invalid_phone")


def test_parameter_mismatch_is_blocked_with_detail():
    ok, reason = eligible(params={"body": ["only one"]})
    assert not ok
    assert reason.startswith("bad_params")
