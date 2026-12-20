"""Account state, circuit breaker and account-level webhook events."""
import pytest

from app.services import account_events
from app.services.account_events import (
    close_circuit,
    get_account_state,
    handle_account_event,
    is_circuit_open,
    open_circuit,
    parse_limit,
    sync_account_state,
)
from app.services.whatsapp import WhatsAppService


@pytest.fixture
def alerts(monkeypatch):
    sent = []

    async def fake_alert(severity, title, detail=""):
        sent.append((severity, title, detail))

    monkeypatch.setattr(account_events, "send_alert", fake_alert)
    return sent


@pytest.mark.parametrize("value, expected", [
    ("TIER_50", (50, False)),
    ("TIER_250", (250, False)),
    ("TIER_1K", (1000, False)),
    ("TIER_2K", (2000, False)),
    ("TIER_10K", (10000, False)),
    ("TIER_100K", (100000, False)),
    ("TIER_UNLIMITED", (None, True)),
    ("TIER_NOT_SET", (None, False)),
    ("2000", (2000, False)),
    (2000, (2000, False)),
    (None, (None, False)),
    ("garbage", (None, False)),
    (0, (None, False)),
])
def test_parse_limit(value, expected):
    assert parse_limit(value) == expected


@pytest.mark.asyncio
async def test_circuit_opens_once_and_alerts_once(alerts):
    assert not await is_circuit_open()
    assert await open_circuit("meta_error_131048", 131048) is True
    assert await open_circuit("again", 190) is False
    assert await is_circuit_open()
    state = await get_account_state()
    assert state["circuit"]["reason"] == "meta_error_131048"
    assert state["circuit"]["code"] == 131048
    assert [a[0] for a in alerts] == ["critical"]


@pytest.mark.asyncio
async def test_circuit_closes(alerts):
    await open_circuit("x")
    assert await close_circuit("alice") is True
    assert await close_circuit("alice") is False
    assert not await is_circuit_open()
    assert (await get_account_state())["circuit"]["closed_by"] == "alice"


@pytest.mark.asyncio
async def test_limit_change_event_is_stored(alerts):
    await handle_account_event("phone_number_quality_update", {
        "display_phone_number": "15550783881",
        "event": "THROUGHPUT_UPGRADE",
        "current_limit": "TIER_2K",
    })
    state = await get_account_state()
    assert state["messaging_limit"] == 2000
    assert state["messaging_limit_unlimited"] is False
    assert state["messaging_limit_tier"] == "TIER_2K"
    assert state["last_event"]["event"] == "THROUGHPUT_UPGRADE"
    assert alerts == []


@pytest.mark.asyncio
async def test_new_limit_field_wins_and_unlimited_is_stored(alerts):
    await handle_account_event("phone_number_quality_update", {
        "current_limit": "TIER_250",
        "max_daily_conversations_per_business": "TIER_UNLIMITED",
    })
    state = await get_account_state()
    assert state["messaging_limit"] is None
    assert state["messaging_limit_unlimited"] is True


@pytest.mark.asyncio
async def test_capability_update_stores_the_limit(alerts):
    await handle_account_event("business_capability_update", {
        "max_daily_conversation_per_phone": 1000,
        "max_phone_numbers_per_business": 25,
    })
    assert (await get_account_state())["messaging_limit"] == 1000


@pytest.mark.asyncio
async def test_tier_not_set_keeps_the_stored_limit(alerts):
    await handle_account_event("business_capability_update", {
        "max_daily_conversation_per_phone": 1000
    })
    await handle_account_event("phone_number_quality_update", {
        "current_limit": "TIER_NOT_SET"
    })
    assert (await get_account_state())["messaging_limit"] == 1000


@pytest.mark.asyncio
async def test_a_lower_limit_raises_a_warning(alerts):
    await handle_account_event("business_capability_update", {
        "max_daily_conversation_per_phone": 2000
    })
    await handle_account_event("phone_number_quality_update", {
        "current_limit": "TIER_250"
    })
    assert (await get_account_state())["messaging_limit"] == 250
    assert [a[0] for a in alerts] == ["warning"]


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [
    "ACCOUNT_VIOLATION", "ACCOUNT_RESTRICTION", "DISABLED_UPDATE", "ACCOUNT_DELETED",
])
async def test_account_update_violations_open_the_circuit(alerts, event):
    await handle_account_event("account_update", {"event": event})
    assert await is_circuit_open()
    assert (await get_account_state())["circuit"]["reason"] == f"account_update:{event}"


@pytest.mark.asyncio
async def test_harmless_account_update_leaves_the_circuit_closed(alerts):
    await handle_account_event("account_update", {"event": "VERIFIED_ACCOUNT"})
    assert not await is_circuit_open()
    assert (await get_account_state())["last_event"]["event"] == "VERIFIED_ACCOUNT"


@pytest.mark.asyncio
async def test_account_alert_raises_an_alert_until_resolved(alerts):
    await handle_account_event("account_alerts", {
        "alert_severity": "CRITICAL", "alert_status": "ACTIVE",
        "alert_type": "RESTRICTED", "alert_description": "contains text",
    })
    assert [a[0] for a in alerts] == ["critical"]
    assert "contains text" not in alerts[0][2]
    await handle_account_event("account_alerts", {
        "alert_severity": "CRITICAL", "alert_status": "RESOLVED",
        "alert_type": "RESTRICTED",
    })
    assert len(alerts) == 1


@pytest.mark.asyncio
async def test_unknown_fields_and_bad_values_are_ignored(alerts):
    await handle_account_event("something_else", {"x": 1})
    await handle_account_event("account_update", None)
    assert alerts == []


@pytest.mark.asyncio
async def test_sync_reads_limit_and_quality_from_meta(fake_meta, alerts):
    service = WhatsAppService()
    try:
        state = await sync_account_state(service)
    finally:
        await service.close()
    assert state["messaging_limit"] == 250
    assert state["quality_rating"] == "GREEN"
    assert state["last_synced_at"] is not None
    request = fake_meta.calls("phone")[0]
    assert "whatsapp_business_manager_messaging_limit" in request.query["fields"]


@pytest.mark.asyncio
async def test_red_quality_opens_the_circuit_and_recovery_closes_it(alerts):
    await account_events.apply_quality("RED")
    assert await is_circuit_open()
    await account_events.apply_quality("YELLOW")
    assert not await is_circuit_open()


@pytest.mark.asyncio
async def test_quality_recovery_does_not_close_an_operator_circuit(alerts):
    await open_circuit("meta_error_131042", 131042)
    await account_events.apply_quality("GREEN")
    assert await is_circuit_open()
