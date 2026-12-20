import pytest
from bson import ObjectId

from app.models.schemas import COL_CAMPAIGN_RECIPIENTS, COL_MESSAGES, COL_TEMPLATES
from app.services.database import Database
from app.services.reporting import campaign_report
from app.utils.clock import utcnow


async def _seed(campaign_id):
    recipients = [
        {"state": "read", "reply": {"at": utcnow(), "type": "button", "payload": "shop_now"}},
        {"state": "delivered"},
        {"state": "delivered"},
        {"state": "failed", "error": {"code": 131049}},
        {"state": "failed", "error": {"code": 131049}},
        {"state": "failed", "error": {"code": 131050}},
        {"state": "skipped"},
    ]
    for index, row in enumerate(recipients):
        await Database.collection(COL_CAMPAIGN_RECIPIENTS).insert_one(
            {"campaign_id": campaign_id, "contact_id": ObjectId(), "index": index, **row}
        )
    template = {"name": "diwali_offer", "language": "en_US", "category": "marketing"}
    outbound = [
        {"wamid": "w1", "pricing": {"billable": True, "category": "marketing", "pricing_model": "PMP"}},
        {"wamid": "w2", "pricing": {"billable": True, "category": "marketing", "pricing_model": "PMP"}},
        {"wamid": "w3", "pricing": {"billable": False, "category": "service", "pricing_model": "PMP"}},
        {"wamid": "w4"},
    ]
    for row in outbound:
        await Database.collection(COL_MESSAGES).insert_one({
            "direction": "outbound", "campaign_id": str(campaign_id),
            "template": template, **row,
        })
    # Another campaign must not leak into the report.
    await Database.collection(COL_CAMPAIGN_RECIPIENTS).insert_one(
        {"campaign_id": ObjectId(), "state": "read"}
    )
    await Database.collection(COL_TEMPLATES).insert_one({
        "name": "diwali_offer", "language": "en_US", "category": "marketing",
        "status": "APPROVED", "quality_score": {"score": "GREEN"},
    })


@pytest.mark.asyncio
async def test_campaign_report_counts_failures_cost_replies_and_quality():
    campaign_id = ObjectId()
    await _seed(campaign_id)

    report = await campaign_report(campaign_id)

    assert report["campaign_id"] == str(campaign_id)
    assert report["total"] == 7
    assert report["by_state"] == {"read": 1, "delivered": 2, "failed": 3, "skipped": 1}
    assert report["failures_by_code"] == {"131049": 2, "131050": 1}
    assert report["cost"] == {
        "billable_messages": 2,
        "by_category": {"marketing": 2},
        "by_pricing_model": {"PMP": 2},
    }
    assert report["replies"] == 1
    assert report["template_quality"] == [{
        "name": "diwali_offer", "language": "en_US", "category": "marketing",
        "status": "APPROVED", "quality": "GREEN",
    }]


@pytest.mark.asyncio
async def test_campaign_report_accepts_the_id_as_a_string():
    campaign_id = ObjectId()
    await _seed(campaign_id)

    report = await campaign_report(str(campaign_id))

    assert report["total"] == 7
    assert report["replies"] == 1


@pytest.mark.asyncio
async def test_campaign_report_for_an_empty_campaign():
    report = await campaign_report(ObjectId())

    assert report["total"] == 0
    assert report["by_state"] == {}
    assert report["failures_by_code"] == {}
    assert report["cost"]["billable_messages"] == 0
    assert report["replies"] == 0
    assert report["template_quality"] == []
