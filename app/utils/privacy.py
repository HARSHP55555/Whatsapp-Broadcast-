"""Helpers that keep personal data out of logs."""


def mask_phone(value: str) -> str:
    """
    Mask a phone number (or any identifier such as a BSUID) for logging.

    Keeps a leading "+" and the last 4 characters, e.g. "+919876543210" becomes
    "+*********3210". Values of 4 characters or fewer are fully masked.
    """
    if not value:
        return ""
    value = str(value)
    prefix = "+" if value.startswith("+") else ""
    body = value[len(prefix):]
    if len(body) <= 4:
        return prefix + "*" * len(body)
    return prefix + "*" * (len(body) - 4) + body[-4:]
