import pytest

from app.utils.phone import normalize_e164, to_wa_id


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("+919876543210", "+919876543210"),
        ("+91 98765-43210", "+919876543210"),
        ("+1 (415) 555-2671", "+14155552671"),
        ("00919876543210", "+919876543210"),
        ("  +447911123456 ", "+447911123456"),
    ],
)
def test_normalize_accepts_e164_forms(raw, expected):
    assert normalize_e164(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "919876543210", "9876543210", "+", "+0123456789", "+12", "+1234567",
     "+1234567890123456", "+91abc6543210", "++919876543210", None],
)
def test_normalize_rejects_invalid_numbers(raw):
    with pytest.raises(ValueError):
        normalize_e164(raw)


def test_default_country_code_applies_to_national_numbers():
    assert normalize_e164("09876543210", "91") == "+919876543210"
    assert normalize_e164("9876543210", "+91") == "+919876543210"
    assert normalize_e164("+14155552671", "91") == "+14155552671"


def test_default_country_code_must_be_digits():
    with pytest.raises(ValueError):
        normalize_e164("9876543210", "IN")


def test_to_wa_id_strips_plus():
    assert to_wa_id("+919876543210") == "919876543210"


@pytest.mark.parametrize("raw", ["919876543210", "+abc", "", "+0123456789"])
def test_to_wa_id_rejects_non_e164(raw):
    with pytest.raises(ValueError):
        to_wa_id(raw)