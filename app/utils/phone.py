"""Phone number helpers (E.164)."""
import re

_E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")
_SEPARATORS_RE = re.compile(r"[\s\-().]")


def normalize_e164(raw: str, default_country_code: str = "") -> str:
    """
    Normalize a phone number to strict E.164 ("+" followed by 8 to 15 digits).

    Numbers without a leading "+" or "00" are only accepted when
    default_country_code (digits, no "+") is given. They are then treated as
    national numbers and a leading trunk zero is dropped.

    Raises:
        ValueError: if the number cannot be normalized
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Phone number is empty")

    cleaned = _SEPARATORS_RE.sub("", raw)
    if cleaned.startswith("+"):
        candidate = cleaned
    elif cleaned.startswith("00"):
        candidate = "+" + cleaned[2:]
    elif default_country_code:
        country = default_country_code.lstrip("+")
        if not country.isdigit():
            raise ValueError("Invalid default country code")
        candidate = "+" + country + cleaned.lstrip("0")
    else:
        raise ValueError("Phone number must be in E.164 format, starting with '+'")

    if not _E164_RE.match(candidate):
        raise ValueError("Phone number is not valid E.164")
    return candidate


def to_wa_id(e164: str) -> str:
    """Convert an E.164 number to the digits-only form used by the Cloud API."""
    if not isinstance(e164, str) or not _E164_RE.match(e164):
        raise ValueError("Phone number is not valid E.164")
    return e164[1:]
