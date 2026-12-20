"""
Campaign reporting

Builds a report from campaign_recipients and the outbound messages: counts by
state, failures by Meta error code, billable messages from the pricing the
status webhooks carry, replies, and the quality of the templates used.
"""
from typing import Any, Dict, List

from bson import ObjectId

from app.models.schemas import (
    COL_CAMPAIGN_RECIPIENTS,
    COL_MESSAGES,
    COL_TEMPLATES,
)
from app.models.states import RS_FAILED
from app.services.database import Database


def _id_variants(campaign_id: Any) -> List[Any]:
    """Campaign ids are stored as ObjectId or string depending on the writer."""
    variants: List[Any] = [campaign_id]
    if isinstance(campaign_id, ObjectId):
        variants.append(str(campaign_id))
    elif isinstance(campaign_id, str):
        try:
            variants.append(ObjectId(campaign_id))
        except Exception:
            pass
    return variants


def _quality(template: Dict) -> Any:
    quality = template.get("quality_score", template.get("quality"))
    if isinstance(quality, dict):
        return quality.get("score")
    return quality


async def campaign_report(campaign_id: Any) -> Dict:
    """
    Report on one campaign.

    Meta's status webhooks carry the billing category and whether a message is
    billable, not an amount. The report therefore counts billable messages per
    category and pricing model. Multiply by your rate card for money.
    """
    match = {"campaign_id": {"$in": _id_variants(campaign_id)}}
    recipients = Database.collection(COL_CAMPAIGN_RECIPIENTS)
    messages = Database.collection(COL_MESSAGES)

    by_state: Dict[str, int] = {}
    async for row in recipients.aggregate(
        [{"$match": match}, {"$group": {"_id": "$state", "count": {"$sum": 1}}}]
    ):
        by_state[row["_id"]] = row["count"]
    total = sum(by_state.values())

    failures: Dict[str, int] = {}
    async for row in recipients.aggregate([
        {"$match": {**match, "state": RS_FAILED}},
        {"$group": {"_id": "$error.code", "count": {"$sum": 1}}},
    ]):
        failures[str(row["_id"])] = row["count"]

    replies = await recipients.count_documents(
        {**match, "reply": {"$exists": True, "$ne": None}}
    )

    billable = 0
    by_category: Dict[str, int] = {}
    by_model: Dict[str, int] = {}
    templates_used: Dict[tuple, Dict] = {}
    async for message in messages.find({**match, "direction": "outbound"}):
        pricing = message.get("pricing") or {}
        if pricing.get("billable"):
            billable += 1
            category = pricing.get("category") or "unknown"
            by_category[category] = by_category.get(category, 0) + 1
            model = pricing.get("pricing_model") or "unknown"
            by_model[model] = by_model.get(model, 0) + 1
        template = message.get("template") or {}
        if template.get("name"):
            templates_used[(template["name"], template.get("language"))] = template

    template_quality = []
    for (name, language), used in templates_used.items():
        stored = await Database.collection(COL_TEMPLATES).find_one(
            {"name": name, "language": language}
        ) or {}
        template_quality.append({
            "name": name,
            "language": language,
            "category": used.get("category") or stored.get("category"),
            "status": stored.get("status"),
            "quality": _quality(stored),
        })

    return {
        "campaign_id": str(campaign_id),
        "total": total,
        "by_state": by_state,
        "failures_by_code": failures,
        "cost": {
            "billable_messages": billable,
            "by_category": by_category,
            "by_pricing_model": by_model,
        },
        "replies": replies,
        "template_quality": template_quality,
    }
