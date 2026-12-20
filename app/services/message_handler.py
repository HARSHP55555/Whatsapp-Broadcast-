"""
Message Handler Service
Processes incoming WhatsApp messages and implements bot logic
"""
from datetime import timedelta
from typing import Dict, Optional, Tuple

from app.config import settings
from app.services import contacts as contacts_service
from app.services import flow
from app.services import optout
from app.services import status as status_service
from app.services.database import Database
from app.services.flow import MENU_OPTIONS, WELCOME_MESSAGE, send_main_menu  # noqa: F401
from app.services.whatsapp import WhatsAppService
from app.utils.clock import utcnow
from app.utils.logger import logger
from app.utils.phone import normalize_e164
from app.utils.privacy import mask_phone

GREETINGS = ("hello", "hi", "hey")

# Message types that need no reply. Each is acknowledged and not answered.
IGNORED_TYPES = ("reaction", "sticker", "contacts", "order", "system", "unsupported")

HELP_MESSAGE = (
    "🤖 *Indian Kitchen Foods*\n\n"
    "• hi - Say hello\n"
    "• menu - Show the menu\n"
    "• help - Show this message\n"
    "• info - About us\n"
    "• stop - Stop receiving messages from us"
)

INFO_MESSAGE = (
    "ℹ *About Indian Kitchen Foods*\n\n"
    "Authentic Indian ready-to-eat meals, delivered to your doorstep.\n\n"
    "Type 'menu' to explore, or 'stop' to unsubscribe."
)


def _selection(message: Dict) -> Optional[str]:
    """The button payload or interactive reply id of a message, if any."""
    if message.get("type") == "button" or "button" in message:
        return (message.get("button") or {}).get("payload")
    interactive = message.get("interactive")
    if isinstance(interactive, dict):
        reply = interactive.get(interactive.get("type") or "")
        return reply.get("id") if isinstance(reply, dict) else None
    return None


def _is_stop(message: Dict) -> bool:
    """True when the message is a STOP keyword, a stop button or a stop reply."""
    message_type = message.get("type")
    if message_type == "text":
        return optout.is_opt_out_keyword((message.get("text") or {}).get("body"))
    if message_type == "button":
        button = message.get("button") or {}
        return optout.is_opt_out_keyword(
            button.get("payload")
        ) or optout.is_opt_out_keyword(button.get("text"))
    if message_type == "interactive":
        return optout.is_opt_out_keyword(_selection(message))
    return False


def _identity(message: Dict, value: Dict) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Return (phone_e164, bsuid, profile name) for the sender."""
    wa_id = message.get("from")
    bsuid = message.get("from_user_id")
    name = None
    for entry in (value or {}).get("contacts") or []:
        if not isinstance(entry, dict):
            continue
        same_phone = wa_id and entry.get("wa_id") == wa_id
        same_user = bsuid and entry.get("user_id") == bsuid
        if same_phone or same_user:
            name = (entry.get("profile") or {}).get("name")
            bsuid = bsuid or entry.get("user_id")
            wa_id = wa_id or entry.get("wa_id")
    phone = None
    if wa_id:
        try:
            phone = normalize_e164("+" + str(wa_id))
        except ValueError:
            phone = None
    return phone, bsuid, name


class MessageHandler:
    """Handles incoming WhatsApp messages and implements bot logic"""

    def __init__(self):
        self.whatsapp = WhatsAppService()
        self.db = Database()

    async def process_message(self, message: Dict, value: Dict):
        """
        Process an incoming message

        Args:
            message: Message object from webhook
            value: Value object containing metadata
        """
        claimed = False
        welcome_token = None
        message_id = message.get("id")
        try:
            message_type = message.get("type")
            wa_id = message.get("from")
            sender = wa_id or message.get("from_user_id")
            message_id = message.get("id")
            timestamp = message.get("timestamp")

            if not message_id or not sender:
                logger.warning("Ignoring message without an ID or sender")
                return

            if not await self.db.claim_message(message_id):
                logger.info(f"Ignoring duplicate message: {message_id}")
                return
            claimed = True

            logger.info(
                "Processing %s message from %s", message_type, mask_phone(sender)
            )

            try:
                await self.whatsapp.mark_as_read(message_id)
            except Exception as e:
                logger.warning("Could not mark message %s as read: %s", message_id, e)

            contact, first_contact = await self._track_contact(message, value)
            if contact is None:
                logger.warning("Ignoring message from an unusable sender id")
                await self.db.complete_message(message_id)
                return
            context_id = (message.get("context") or {}).get("id")
            selection = _selection(message)

            # Reduced copy: no message text, no media, no profile data.
            reduced = {"type": message_type, "context_id": context_id, "selection": selection}
            await self.db.save_message({
                "message_id": message_id,
                "direction": "inbound",
                "from": sender,
                "type": message_type,
                "timestamp": timestamp,
                "data": {k: v for k, v in reduced.items() if v is not None},
                "expires_at": utcnow() + timedelta(
                    days=settings.INBOUND_MESSAGE_RETENTION_DAYS
                ),
            })

            if message_type in IGNORED_TYPES:
                logger.info("Ignoring %s message", message_type)
                await contacts_service.touch_inbound(contact["_id"])
                await self.db.complete_message(message_id)
                return

            attribution = await flow.attribute_reply(
                context_id, contact, message_type, selection
            )

            # STOP is checked before any keyword or menu handling.
            if _is_stop(message):
                await optout.apply_opt_out(
                    contact,
                    optout.CHANNEL_KEYWORD if message_type == "text" else optout.CHANNEL_BUTTON,
                    whatsapp=self.whatsapp,
                    recipient=sender,
                )
                await contacts_service.touch_inbound(contact["_id"])
                await self.db.complete_message(message_id)
                return

            welcome = False
            marker = attribution["wamid"] if attribution else (
                flow.FIRST_CONTACT_MARKER if first_contact else None
            )
            if marker and self._welcome_applies(message_type, selection):
                welcome_token = await flow.claim_welcome(contact["_id"], marker)
                welcome = welcome_token is not None

            # Route to appropriate handler based on message type
            if message_type == "text":
                await self.handle_text_message(message, sender, welcome=welcome)
            elif message_type == "button":
                await self.handle_button_message(message, sender, welcome=welcome)
            elif message_type == "image":
                await self.handle_image_message(message, sender)
            elif message_type == "document":
                await self.handle_document_message(message, sender)
            elif message_type == "audio":
                await self.handle_audio_message(message, sender)
            elif message_type == "video":
                await self.handle_video_message(message, sender)
            elif message_type == "location":
                await self.handle_location_message(message, sender)
            elif message_type == "interactive":
                await self.handle_interactive_message(message, sender)
            else:
                logger.warning(f"Unsupported message type: {message_type}")

            await contacts_service.touch_inbound(contact["_id"])
            await self.db.complete_message(message_id)
        except Exception as e:
            logger.error(f"Error processing message: {type(e).__name__}", exc_info=True)
            if welcome_token is not None:
                await flow.release_welcome(welcome_token)
            if claimed:
                await self.db.release_message(message_id)
            raise

    async def _track_contact(
        self, message: Dict, value: Dict
    ) -> Tuple[Optional[Dict], bool]:
        """
        Find or create the sender's contact. Returns (contact, first_contact),
        or (None, False) when the sender has no usable phone number or user id.
        """
        phone, bsuid, name = _identity(message, value)
        if not phone and not bsuid:
            return None, False
        contact, _ = await contacts_service.upsert_contact(
            phone_e164=phone, bsuid=bsuid, name=name
        )
        return contact, contact.get("last_inbound_at") is None

    @staticmethod
    def _welcome_applies(message_type: str, selection: Optional[str]) -> bool:
        """Free text and unknown quick-reply payloads open the welcome and menu."""
        if message_type == "text":
            return True
        if message_type == "button":
            return flow.route_selection(selection) is None
        return False

    async def handle_text_message(
        self, message: Dict, from_number: str, welcome: bool = False
    ):
        """
        Handle text messages - Implement your bot logic here

        Args:
            message: Message object
            from_number: Sender's phone number
            welcome: Send the welcome and menu whatever the text says
        """
        text = message.get("text", {}).get("body", "").strip()
        text_lower = text.lower()

        logger.info("Received text message (%d characters)", len(text))

        if text_lower in GREETINGS or welcome:
            await self.send_main_menu(from_number, include_welcome=True)

        elif text_lower == "help":
            await self.whatsapp.send_text_message(to=from_number, message=HELP_MESSAGE)

        elif text_lower == "menu":
            await self.send_main_menu(from_number)

        elif text_lower == "info":
            await self.whatsapp.send_text_message(to=from_number, message=INFO_MESSAGE)

        else:
            await self.whatsapp.send_text_message(
                to=from_number,
                message=flow.FALLBACK_MESSAGE,
            )

    async def handle_button_message(
        self, message: Dict, from_number: str, welcome: bool = False
    ):
        """Handle a template quick-reply tap: the payload picks the flow action."""
        payload = (message.get("button") or {}).get("payload")
        logger.info("Quick-reply tapped: %s", payload)
        reply = flow.route_selection(payload)
        if reply:
            await self.whatsapp.send_text_message(to=from_number, message=reply)
        else:
            await self.send_main_menu(from_number, include_welcome=welcome)

    async def send_main_menu(  # noqa: F811 (module name re-exported for callers)
        self, from_number: str, include_welcome: bool = False
    ):
        """Send the welcome text when requested, followed by the main menu."""
        await flow.send_main_menu(self.whatsapp, from_number, include_welcome)

    async def handle_image_message(self, message: Dict, from_number: str):
        """Handle image messages"""
        logger.info("Received image message")

        await self.whatsapp.send_text_message(
            to=from_number,
            message="📸 I received your image! Image processing is not implemented yet."
        )

    async def handle_document_message(self, message: Dict, from_number: str):
        """Handle document messages"""
        document = message.get("document", {})
        filename = document.get("filename", "unknown")
        logger.info("Received document message")

        await self.whatsapp.send_text_message(
            to=from_number,
            message=f"📄 I received your document: {filename}"
        )

    async def handle_audio_message(self, message: Dict, from_number: str):
        """Handle audio messages"""
        logger.info("Received audio message")

        await self.whatsapp.send_text_message(
            to=from_number,
            message="🎵 I received your audio message!"
        )

    async def handle_video_message(self, message: Dict, from_number: str):
        """Handle video messages"""
        logger.info("Received video message")

        await self.whatsapp.send_text_message(
            to=from_number,
            message="🎥 I received your video!"
        )

    async def handle_location_message(self, message: Dict, from_number: str):
        """Handle location messages"""
        location = message.get("location", {})
        latitude = location.get("latitude")
        longitude = location.get("longitude")
        logger.info("Received location message")

        await self.whatsapp.send_text_message(
            to=from_number,
            message=f"📍 I received your location:\nLat: {latitude}\nLon: {longitude}"
        )

    async def handle_interactive_message(self, message: Dict, from_number: str):
        """Handle interactive message responses (buttons, lists)"""
        selection_id = _selection(message)

        logger.info("Interactive option selected: %s", selection_id)

        reply = flow.route_selection(selection_id)
        if reply:
            await self.whatsapp.send_text_message(to=from_number, message=reply)
        else:
            await self.whatsapp.send_text_message(
                to=from_number,
                message=flow.FALLBACK_MESSAGE,
            )

    async def process_status(self, status: Dict):
        """
        Process message status updates

        Args:
            status: Status object from webhook
        """
        try:
            await status_service.process_status(status)
        except Exception as e:
            logger.error(f"Error processing status: {type(e).__name__}", exc_info=True)
            raise
