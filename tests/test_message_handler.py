import pytest

from app.services.message_handler import MessageHandler


class FakeDatabase:
    def __init__(self):
        self.claimed = set()
        self.saved = []

    async def claim_message(self, message_id):
        if message_id in self.claimed:
            return False
        self.claimed.add(message_id)
        return True

    async def save_message(self, message):
        self.saved.append(message)
        return message["message_id"]

    async def complete_message(self, message_id):
        pass

    async def release_message(self, message_id):
        pass


class FakeWhatsApp:
    def __init__(self):
        self.sent = []
        self.menus = []

    async def mark_as_read(self, message_id):
        raise RuntimeError("temporary authentication failure")

    async def send_text_message(self, to, message, preview_url=False):
        self.sent.append((to, message))
        return {"messages": [{"id": "outgoing-id"}]}

    async def send_list(self, to, body_text, button_text, sections, **kwargs):
        self.menus.append((to, body_text, button_text, sections))
        return {"messages": [{"id": "outgoing-id"}]}


@pytest.mark.asyncio
async def test_mark_as_read_failure_does_not_block_reply_or_duplicate_processing():
    handler = MessageHandler()
    database = FakeDatabase()
    whatsapp = FakeWhatsApp()
    handler.db = database
    handler.whatsapp = whatsapp
    message = {
        "id": "wamid-incoming",
        "from": "15551234567",
        "timestamp": "1700000000",
        "type": "text",
        "text": {"body": "hello"},
    }

    await handler.process_message(message, {})
    await handler.process_message(message, {})

    assert len(whatsapp.sent) == 1
    assert len(database.saved) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("greeting", ["Hi", "Hello", "Hey", " hI "])
async def test_greeting_sends_welcome_and_five_option_menu(greeting):
    handler = MessageHandler()
    whatsapp = FakeWhatsApp()
    handler.whatsapp = whatsapp

    await handler.handle_text_message({"text": {"body": greeting}}, "15551234567")

    assert len(whatsapp.sent) == 1
    assert "Namaste! 🙏 Welcome to *Indian Kitchen Foods!* ❤️" in whatsapp.sent[0][1]
    assert "Craving delicious Indian food?" in whatsapp.sent[0][1]
    assert len(whatsapp.menus) == 1
    _, body_text, button_text, sections = whatsapp.menus[0]
    assert body_text == "What would you like to explore today?"
    assert button_text == "Explore Menu"
    assert [row["id"] for row in sections[0]["rows"]] == [
        "shop_now",
        "explore_bestsellers",
        "view_offers",
        "explore_products",
        "contact_support",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selection_id", "expected"),
    [
        ("shop_now", "Great choice! 🛍️ Let's start shopping."),
        ("explore_bestsellers", "⭐ Discover our most-loved Indian Kitchen Foods products!"),
        ("view_offers", "🔥 Stay tuned for exciting offers"),
        ("explore_products", "📦 Explore our delicious range"),
        ("contact_support", "👨‍💻 We're here to help!"),
    ],
)
async def test_menu_selection_uses_id_and_sends_expected_response(selection_id, expected):
    handler = MessageHandler()
    whatsapp = FakeWhatsApp()
    handler.whatsapp = whatsapp

    await handler.handle_interactive_message(
        {"interactive": {"type": "list_reply", "list_reply": {"id": selection_id}}},
        "15551234567",
    )

    assert len(whatsapp.sent) == 1
    assert expected in whatsapp.sent[0][1]


@pytest.mark.asyncio
async def test_unknown_input_and_menu_command_are_handled():
    handler = MessageHandler()
    whatsapp = FakeWhatsApp()
    handler.whatsapp = whatsapp

    await handler.handle_text_message({"text": {"body": "something else"}}, "15551234567")
    await handler.handle_text_message({"text": {"body": " MENU "}}, "15551234567")

    assert "type 'menu'" in whatsapp.sent[0][1]
    assert len(whatsapp.menus) == 1


@pytest.mark.asyncio
async def test_unknown_interactive_selection_is_handled():
    handler = MessageHandler()
    whatsapp = FakeWhatsApp()
    handler.whatsapp = whatsapp

    await handler.handle_interactive_message(
        {"interactive": {"type": "list_reply", "list_reply": {"id": "unknown"}}},
        "15551234567",
    )

    assert "type 'menu'" in whatsapp.sent[0][1]
