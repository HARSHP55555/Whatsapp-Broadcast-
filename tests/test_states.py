import pytest

from app.models.states import (
    RECIPIENT_STATES,
    can_transition,
    next_message_status,
)


@pytest.mark.parametrize(
    "current,incoming,expected",
    [
        (None, "accepted", "accepted"),
        (None, "delivered", "delivered"),
        ("accepted", "sent", "sent"),
        ("sent", "delivered", "delivered"),
        ("delivered", "read", "read"),
        ("sent", "read", "read"),  # read without delivered is valid
        ("accepted", "failed", "failed"),
        ("sent", "failed", "failed"),
        (None, "failed", "failed"),
        ("delivered", "sent", None),  # late "sent" never overwrites "delivered"
        ("read", "delivered", None),
        ("delivered", "accepted", None),
        ("delivered", "failed", None),  # failed never overwrites delivered
        ("read", "failed", None),  # nor read
        ("failed", "delivered", None),  # failed is terminal
        ("failed", "failed", None),
        ("sent", "sent", None),  # duplicate
        ("sent", "deleted", None),  # unknown status
        ("sent", "", None),
    ],
)
def test_next_message_status(current, incoming, expected):
    assert next_message_status(current, incoming) == expected


@pytest.mark.parametrize(
    "from_state,to_state",
    [
        ("queued", "sending"),
        ("queued", "skipped"),
        ("queued", "cancelled"),
        ("deferred", "queued"),
        ("sending", "accepted"),
        ("sending", "delivered"),
        ("sending", "unknown"),
        ("sending", "queued"),
        ("accepted", "sent"),
        ("sent", "delivered"),
        ("delivered", "read"),
        ("unknown", "queued"),
        ("unknown", "delivered"),
    ],
)
def test_allowed_recipient_transitions(from_state, to_state):
    assert can_transition(from_state, to_state)


@pytest.mark.parametrize(
    "from_state,to_state",
    [
        ("read", "delivered"),
        ("read", "failed"),
        ("delivered", "failed"),
        ("failed", "queued"),
        ("skipped", "queued"),
        ("cancelled", "queued"),
        ("queued", "delivered"),
        ("queued", "queued"),
        ("nonsense", "queued"),
        ("queued", "nonsense"),
    ],
)
def test_forbidden_recipient_transitions(from_state, to_state):
    assert not can_transition(from_state, to_state)


def test_every_recipient_state_is_known_to_the_machine():
    for state in RECIPIENT_STATES:
        assert not can_transition(state, state)