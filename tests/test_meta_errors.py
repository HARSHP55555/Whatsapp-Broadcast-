import pytest

from app.services import meta_errors as me
from app.services.meta_errors import MetaErrorClass, classify_meta_error

DAY = 24 * 60 * 60


@pytest.mark.parametrize(
    "code, kind, retryable, suppress, pause_all, alert, resync",
    [
        (130429, me.THROTTLE, True, False, False, False, False),
        (80007, me.THROTTLE, True, False, False, False, False),
        (131056, me.THROTTLE, True, False, False, False, False),
        (131047, me.WINDOW_CLOSED, False, False, False, False, False),
        (131049, me.DEFER_24H, True, False, False, False, False),
        (131050, me.OPT_OUT, False, True, False, False, False),
        (131048, me.PAUSE_ALL, False, False, True, True, False),
        (131026, me.UNDELIVERABLE, False, False, False, False, False),
        (131042, me.PAUSE_ALL, False, False, True, True, False),
        (132000, me.BUILDER_BUG, False, False, False, True, False),
        (132001, me.TEMPLATE_RESYNC, False, False, False, False, True),
        (132007, me.TEMPLATE_DISABLED, False, False, False, True, True),
        (132012, me.BUILDER_BUG, False, False, False, True, False),
        (132015, me.TEMPLATE_PAUSED, False, False, False, True, True),
        (132016, me.TEMPLATE_DISABLED, False, False, False, True, True),
        (190, me.AUTH, False, False, True, True, False),
        (368, me.PAUSE_ALL, False, False, True, True, False),
    ],
)
def test_audit_table_codes(code, kind, retryable, suppress, pause_all, alert, resync):
    result = classify_meta_error(code)
    assert result.kind == kind
    assert result.retryable is retryable
    assert result.suppress is suppress
    assert result.pause_all is pause_all
    assert result.alert is alert
    assert result.resync_templates is resync


def test_marketing_limit_waits_at_least_24_hours():
    assert classify_meta_error(131049).defer_seconds >= DAY


def test_throttle_codes_have_a_backoff_hint():
    for code in (130429, 80007, 131056):
        assert classify_meta_error(code).defer_seconds > 0


def test_code_wins_over_http_status():
    assert classify_meta_error(131050, http_status=400).kind == me.OPT_OUT
    assert classify_meta_error(131056, http_status=500).kind == me.THROTTLE


def test_code_may_be_a_numeric_string():
    assert classify_meta_error("131050").kind == me.OPT_OUT


@pytest.mark.parametrize("subcode", [None, 463, 467])
def test_subcode_does_not_change_auth(subcode):
    assert classify_meta_error(190, 401, subcode).kind == me.AUTH


def test_http_429_without_code_is_throttle():
    result = classify_meta_error(None, 429)
    assert result.kind == me.THROTTLE
    assert result.retryable is True


def test_http_401_without_code_is_auth():
    result = classify_meta_error(None, 401)
    assert result.kind == me.AUTH
    assert result.pause_all is True


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_5xx_without_code_is_transient(status):
    result = classify_meta_error(None, status)
    assert result.kind == me.TRANSIENT
    assert result.retryable is True
    assert result.pause_all is False


def test_unknown_code_on_4xx_is_fatal():
    result = classify_meta_error(999999, 400)
    assert result.kind == me.FATAL
    assert result.retryable is False


def test_unknown_code_on_5xx_is_transient():
    assert classify_meta_error(999999, 503).kind == me.TRANSIENT


def test_none_is_fatal():
    assert classify_meta_error(None).kind == me.FATAL
    assert classify_meta_error(None, None, None).retryable is False


def test_garbage_code_is_fatal():
    assert classify_meta_error("abc", 400).kind == me.FATAL


def test_result_is_frozen():
    result = classify_meta_error(131050)
    assert isinstance(result, MetaErrorClass)
    with pytest.raises(Exception):
        result.kind = me.FATAL


def test_every_kind_is_declared():
    for code in (130429, 131047, 131049, 131050, 131048, 131026, 132000,
                 132001, 132015, 132007, 190, 368):
        assert classify_meta_error(code).kind in me.ALL_KINDS
