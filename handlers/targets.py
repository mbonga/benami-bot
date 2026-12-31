"""Поиск пользователя по @username для команд стражи."""

import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

logger = logging.getLogger(__name__)


async def resolve_username(bot: Bot, db, chat_id: int, username: str) -> int | None:
    """Найти ID по @username: сначала в данных бота, затем запросить Telegram."""
    name = username.lstrip('@').strip()
    if not name:
        return None
    found = await db.find_user_by_username(chat_id, name)
    if found is not None:
        return found
    # Для произвольных имён Bot API часто отвечает chat not found, но если
    # Telegram знает пользователя, вернёт приватный чат — используем этот шанс.
    try:
        chat = await bot.get_chat(f"@{name}")
    except TelegramAPIError:
        return None
    if getattr(chat, 'type', None) != 'private':
        return None
    try:
        await db.remember_user(chat.id, name, chat_id)
    except Exception:
        logger.debug("Не удалось запомнить username %s", name, exc_info=True)
    return chat.id
