"""
Conversation flow

The welcome text and main menu, plus reply handover: attributing a reply to the
campaign message it answers and sending the welcome and menu once.
"""
from typing import Any, Dict, Optional

from bson import ObjectId
from pymongo import ReturnDocument

from app.models.schemas import COL_CAMPAIGN_RECIPIENTS, COL_CONTACTS, COL_MESSAGES
from app.services.database import Database
from app.utils.clock import utcnow

WELCOME_MESSAGE = (
    "Namaste! 🙏 Welcome to *Indian Kitchen Foods!* ❤️\n\n"
    "Craving delicious Indian food?\n\n"
    "Enjoy authentic Indian flavours with our range of ready-to-eat meals, "
    "prepared in minutes and delivered to your doorstep.\n\n"
    "🍛 Delicious meals. Authentic taste. Zero hassle!\n\n"
    "*What would you like to explore today?*"
)

MENU_OPTIONS = {
    "shop_now": "Great choice! 🛍️ Let's start shopping. Our product catalogue is coming up next.",
    "explore_bestsellers": "⭐ Discover our most-loved Indian Kitchen Foods products! Our bestseller collection is coming soon.",
    "view_offers": "🔥 Stay tuned for exciting offers and deals from Indian Kitchen Foods!",
    "explore_products": "📦 Explore our delicious range of ready-to-eat Indian meals! Our product catalogue is coming soon.",
    "contact_support": "👨‍💻 We're here to help! Please share your question and our team will assist you.",
}

FALLBACK_MESSAGE = (
    "Please select an option from the menu, or type 'menu' to see it again."
)

FIRST_CONTACT_MARKER = "first_contact"


def _object_id(value: Any) -> Any:
    try:
        return ObjectId(value)
    except Exception:
        return value


def route_selection(selection_id: Optional[str]) -> Optional[str]:
    """Return the reply for a menu id or button payload, or None if unknown."""
    if not selection_id:
        return None
    return MENU_OPTIONS.get(str(selection_id).strip().lower()) or MENU_OPTIONS.get(
        selection_id
    )


async def send_main_menu(whatsapp, to: str, include_welcome: bool = False) -> None:
    """Send the welcome text when requested, followed by the main menu."""
    if include_welcome:
        await whatsapp.send_text_message(to=to, message=WELCOME_MESSAGE)
    await whatsapp.send_list(
        to=to,
        body_text="What would you like to explore today?",
        button_text="Explore Menu",
        sections=[
            {
                "title": "Indian Kitchen Foods",
                "rows": [
                    {
                        "id": "shop_now",
                        "title": "🛍️ Shop Now",
                        "description": "Start shopping our delicious meals",
                    },
                    {
                        "id": "explore_bestsellers",
                        "title": "⭐ Explore Bestsellers",
                        "description": "Discover our most-loved products",
                    },
                    {
                        "id": "view_offers",
                        "title": "🔥 View Offers",
                        "description": "See our latest deals",
                    },
                    {
                        "id": "explore_products",
                        "title": "📦 Explore Products",
                        "description": "Browse our ready-to-eat meals",
                    },
                    {
                        "id": "contact_support",
                        "title": "👨‍💻 Contact Support",
                        "description": "Get help from our team",
                    },
                ],
            }
        ],
    )


async def attribute_reply(
    context_wamid: Optional[str],
    contact: Dict,
    message_type: str,
    payload: Optional[str] = None,
) -> Optional[Dict]:
    """
    Tie a reply to the campaign message it answers (WhatsApp "context.id").

    Records the first reply on the campaign recipient and the campaign wamid on
    the contact. Returns {"wamid", "campaign_id", "recipient_id"}, or None when
    the context is not a campaign message. Message text is never stored.
    """
    if not context_wamid:
        return None
    outbound = await Database.collection(COL_MESSAGES).find_one(
        {"wamid": context_wamid, "direction": "outbound", "campaign_id": {"$exists": True}}
    )
    if outbound is None:
        return None
    now = utcnow()
    recipient_id = outbound.get("recipient_id")
    if recipient_id is not None:
        key = _object_id(recipient_id)
        await Database.collection(COL_CAMPAIGN_RECIPIENTS).update_one(
            {"_id": key, "reply": {"$exists": False}},
            {"$set": {"reply": {"at": now, "type": message_type, "payload": payload}}},
        )
    await Database.collection(COL_CONTACTS).update_one(
        {"_id": contact["_id"]},
        {"$set": {"last_campaign_wamid": context_wamid, "updated_at": now}},
    )
    return {
        "wamid": context_wamid,
        "campaign_id": outbound.get("campaign_id"),
        "recipient_id": recipient_id,
    }


async def claim_welcome(contact_id: Any, marker: str) -> Optional[Dict]:
    """
    Claim the one welcome for this marker (a campaign wamid or first contact).

    Returns a token for release_welcome, or None when the contact was already
    welcomed for this marker. The claim is atomic, so replays and concurrent
    deliveries send the welcome once.
    """
    before = await Database.collection(COL_CONTACTS).find_one_and_update(
        {"_id": contact_id, "welcomed_for_wamid": {"$ne": marker}},
        {"$set": {"welcomed_for_wamid": marker}},
        return_document=ReturnDocument.BEFORE,
    )
    if before is None:
        return None
    return {"contact_id": contact_id, "previous": before.get("welcomed_for_wamid")}


async def release_welcome(token: Dict) -> None:
    """Undo claim_welcome after a failed send so the redelivery sends it."""
    update: Dict[str, Any]
    if token.get("previous") is None:
        update = {"$unset": {"welcomed_for_wamid": ""}}
    else:
        update = {"$set": {"welcomed_for_wamid": token["previous"]}}
    await Database.collection(COL_CONTACTS).update_one(
        {"_id": token["contact_id"]}, update
    )
