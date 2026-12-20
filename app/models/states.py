"""
Message status and campaign recipient state machines.

Message status (reported by Meta webhooks) is ranked:
accepted(0) < sent(1) < delivered(2) < read(3). A lower rank never overwrites a
higher one, and "read" without "delivered" is valid. "failed" is terminal:
nothing overwrites it, and it never overwrites "delivered" or "read".
"""
from typing import Dict, FrozenSet, Optional

# Message statuses
MSG_ACCEPTED = "accepted"
MSG_SENT = "sent"
MSG_DELIVERED = "delivered"
MSG_READ = "read"
MSG_FAILED = "failed"

MESSAGE_STATUS_RANK: Dict[str, int] = {
    MSG_ACCEPTED: 0,
    MSG_SENT: 1,
    MSG_DELIVERED: 2,
    MSG_READ: 3,
}

# Campaign recipient states
RS_QUEUED = "queued"
RS_SENDING = "sending"
RS_ACCEPTED = "accepted"
RS_SENT = "sent"
RS_DELIVERED = "delivered"
RS_READ = "read"
RS_FAILED = "failed"
RS_DEFERRED = "deferred"
RS_SKIPPED = "skipped"
RS_UNKNOWN = "unknown"
RS_CANCELLED = "cancelled"

RECIPIENT_STATES: FrozenSet[str] = frozenset({
    RS_QUEUED, RS_SENDING, RS_ACCEPTED, RS_SENT, RS_DELIVERED, RS_READ,
    RS_FAILED, RS_DEFERRED, RS_SKIPPED, RS_UNKNOWN, RS_CANCELLED,
})

_DELIVERY_PROGRESS = (RS_ACCEPTED, RS_SENT, RS_DELIVERED, RS_READ, RS_FAILED)

_TRANSITIONS: Dict[str, FrozenSet[str]] = {
    RS_QUEUED: frozenset({RS_SENDING, RS_DEFERRED, RS_SKIPPED, RS_CANCELLED}),
    RS_DEFERRED: frozenset({RS_QUEUED, RS_SKIPPED, RS_CANCELLED}),
    # A status webhook can arrive before the send call returns, so "sending"
    # may jump straight to any delivery state. "queued" and "deferred" cover
    # retries.
    RS_SENDING: frozenset(
        {RS_QUEUED, RS_DEFERRED, RS_UNKNOWN, RS_CANCELLED, *_DELIVERY_PROGRESS}
    ),
    RS_ACCEPTED: frozenset({RS_SENT, RS_DELIVERED, RS_READ, RS_FAILED}),
    RS_SENT: frozenset({RS_DELIVERED, RS_READ, RS_FAILED}),
    RS_DELIVERED: frozenset({RS_READ}),
    RS_READ: frozenset(),
    RS_FAILED: frozenset(),
    # "unknown" means the send outcome is not known. Reconciliation resolves
    # it to a delivery state or back to the queue.
    RS_UNKNOWN: frozenset({RS_QUEUED, *_DELIVERY_PROGRESS}),
    RS_SKIPPED: frozenset(),
    RS_CANCELLED: frozenset(),
}


def next_message_status(current: Optional[str], incoming: str) -> Optional[str]:
    """
    Decide the stored status after a status webhook.

    Returns the status to store, or None when the update must be ignored
    (unknown value, duplicate, out of order, or overwriting a final state).
    """
    if incoming != MSG_FAILED and incoming not in MESSAGE_STATUS_RANK:
        return None
    if current is None:
        return incoming
    if current == incoming or current == MSG_FAILED:
        return None
    if incoming == MSG_FAILED:
        if current in (MSG_DELIVERED, MSG_READ):
            return None
        return MSG_FAILED
    if MESSAGE_STATUS_RANK[incoming] > MESSAGE_STATUS_RANK[current]:
        return incoming
    return None


def can_transition(from_state: str, to_state: str) -> bool:
    """Return True if a campaign recipient may move from from_state to to_state."""
    return to_state in _TRANSITIONS.get(from_state, frozenset())
