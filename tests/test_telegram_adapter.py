import sys
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock


ROOT_DIR = (
    Path(__file__)
    .resolve()
    .parent
    .parent
)

if str(ROOT_DIR) not in sys.path:
    sys.path.append(
        str(ROOT_DIR)
    )


from integrations.messaging.message_router import (
    MessageRouter
)

from integrations.messaging.telegram_adapter import (
    TelegramAdapter
)


class MockHermes:

    pass


router = MessageRouter(
    MockHermes()
)

adapter = TelegramAdapter(
    router
)


print()
print("=" * 60)
print("TELEGRAM ADAPTER TEST")
print("=" * 60)


message = adapter.normalize(
    text="Analyze NVIDIA",
    user_id="user-123",
    channel_id="chat-456",
    message_id="message-789"
)


print(
    "Normalized:",
    message
)


assert (
    message["source"]
    == "telegram"
)

assert (
    message["text"]
    == "Analyze NVIDIA"
)

assert (
    message["user_id"]
    == "user-123"
)

assert (
    message["channel_id"]
    == "chat-456"
)

assert (
    message["message_id"]
    == "message-789"
)

assert adapter.validate(
    message
)

assert (
    adapter.get_priority()
    == 0
)


print()
print(
    "TELEGRAM ADAPTER TEST PASSED"
)

print("=" * 60)


def test_telegram_handler_reports_processing_exception():
    from integrations.messaging.telegram_bot import TelegramBot

    bot = object.__new__(TelegramBot)
    bot.adapter = MagicMock()
    bot.adapter.route.side_effect = RuntimeError("processing failed")
    bot.formatter = MagicMock()
    status = SimpleNamespace(edit_text=AsyncMock())
    message = SimpleNamespace(text="question", message_id=1, reply_text=AsyncMock(return_value=status))
    update = SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=1),
                             effective_chat=SimpleNamespace(id=2))
    context = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))

    asyncio.run(bot.handle_message(update, context))

    status.edit_text.assert_awaited_once_with("❌ I couldn't complete that request.")