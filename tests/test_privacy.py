from app.utils.privacy import mask_phone


def test_mask_phone_keeps_plus_and_last_four():
    assert mask_phone("+919876543210") == "+********3210"


def test_mask_phone_without_plus():
    assert mask_phone("919876543210") == "********3210"


def test_mask_phone_short_and_empty_values():
    assert mask_phone("1234") == "****"
    assert mask_phone("+12") == "+**"
    assert mask_phone("") == ""
    assert mask_phone(None) == ""


def test_masked_value_hides_the_number():
    assert "98765" not in mask_phone("+919876543210")