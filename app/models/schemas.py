"""
Shared names for the data model: collections, categories and enum-like values.

Document fields are described in plan.md section 5. Timestamps are timezone-aware
UTC from app.utils.clock.utcnow().
"""

# Collection names
COL_MESSAGES = "messages"
COL_USERS = "users"
COL_CONTACTS = "contacts"
COL_SUPPRESSIONS = "suppressions"
COL_TEMPLATES = "templates"
COL_CAMPAIGNS = "campaigns"
COL_CAMPAIGN_RECIPIENTS = "campaign_recipients"
COL_WEBHOOK_EVENTS = "webhook_events"
COL_ACCOUNT_STATE = "account_state"
COL_WORKER_LOCKS = "worker_locks"

ALL_COLLECTIONS = (
    COL_MESSAGES,
    COL_USERS,
    COL_CONTACTS,
    COL_SUPPRESSIONS,
    COL_TEMPLATES,
    COL_CAMPAIGNS,
    COL_CAMPAIGN_RECIPIENTS,
    COL_WEBHOOK_EVENTS,
    COL_ACCOUNT_STATE,
    COL_WORKER_LOCKS,
)

# Template categories
CATEGORY_MARKETING = "marketing"
CATEGORY_UTILITY = "utility"
CATEGORY_AUTHENTICATION = "authentication"
CATEGORIES = (CATEGORY_MARKETING, CATEGORY_UTILITY, CATEGORY_AUTHENTICATION)

# contacts.opt_in.status
OPT_IN_OPTED_IN = "opted_in"
OPT_IN_PENDING = "pending"
OPT_IN_OPTED_OUT = "opted_out"

# contacts.opt_out.scope
OPT_OUT_SCOPE_ALL = "all"
OPT_OUT_SCOPE_MARKETING = "marketing"

# Message direction
DIRECTION_INBOUND = "inbound"
DIRECTION_OUTBOUND = "outbound"

# webhook_events.state
EVENT_RECEIVED = "received"
EVENT_PROCESSING = "processing"
EVENT_DONE = "done"
EVENT_FAILED = "failed"
EVENT_DEAD = "dead"

# Inbound message claim state (messages collection)
CLAIM_PROCESSING = "processing"
CLAIM_DONE = "done"
CLAIM_FAILED = "failed"
